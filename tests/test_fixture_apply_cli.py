"""Fixture CLI exit and report contract."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from blizzard_mock.mock_data.cli import cli
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, Difference, Intention
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRefusal
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_hub import TenantNameRefused


def test_check_seed_reaches_gardening_filler(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from blizzard_mock.mock_data.domain.fixture.application import Document, plan_application
    from blizzard_mock.mock_data.domain.fixture.gardening import GardeningHandler, GardeningSnapshot
    from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture

    fixture = tmp_path / "garden.yaml"
    fixture.write_text(
        "fixture: 1\nkind: gardening\nname: garden\n"
        "scopes: [{slug: src, project: alpha}]\n"
        "routines: [{slug: audit, project: alpha, graph_name: review, default_scope_slug: src}]\n"
        "proposals: [{key: p, routine: audit, class: bug, at: now, title: hi, "
        "body: {generate: {paragraphs: 2}}}]\n"
    )

    class Reader:
        def snapshot(self, keys: frozenset[tuple[str, str]]) -> GardeningSnapshot:
            return GardeningSnapshot(
                config={"projects": [{"slug": "alpha"}]}, graphs={"review": "x"}, project_ids={"alpha": "project"}
            )

    def root(_path: Path) -> Path:
        return tmp_path

    bodies: list[object] = []

    def check(
        paths: tuple[Path, ...], env: str, workspace: Path, prefix: str, tenant: str | None, *, seed: int
    ) -> ApplicationPlan:
        doc = Document(str(paths[0]), parse_fixture(paths[0].read_text(), str(paths[0]), {}))
        plan = plan_application([doc], {"gardening": GardeningHandler(Reader(), seed)}, prefix)
        bodies.append(next(item.value["body"] for item in plan.intentions if item.kind == "proposal"))
        return plan

    monkeypatch.setattr(app, "workspace_root", root)
    monkeypatch.setattr(app, "check_fixtures", check)
    runner = CliRunner()
    for seed in (7, 7, 8):
        result = runner.invoke(cli, ["fixture", "check", str(fixture), "--env", "work", "--seed", str(seed)])
        assert result.exit_code == 0, result.output
    assert bodies[0] == bodies[1] != bodies[2]


def test_apply_reports_differences(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plan = ApplicationPlan((Intention("forge", "f", "create"),), (Difference("source", "s", "locator", "a", "b"),))

    def root(_path: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(app, "workspace_root", root)

    def apply(*_args: object, **_kwargs: object) -> ApplicationPlan:
        return plan

    monkeypatch.setattr(app, "apply_fixtures", apply)
    result = CliRunner().invoke(cli, ["fixture", "apply", "x.yaml", "--env", "test", "--report", "json"])
    assert result.exit_code == 3
    assert json.loads(result.output)["unreconciled"][0]["field"] == "locator"


def test_apply_write_failure_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def root(_path: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(app, "workspace_root", root)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise app.ApplyFailure("write failed")

    monkeypatch.setattr(app, "apply_fixtures", fail)
    result = CliRunner().invoke(cli, ["fixture", "apply", "x.yaml", "--env", "test"])
    assert result.exit_code == 4


@pytest.mark.parametrize("command", ["check", "apply"])
def test_tenant_name_reaches_operation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str) -> None:
    received: list[tuple[object, ...]] = []

    def root(_path: Path) -> Path:
        return tmp_path

    def operation(*args: object, **_kwargs: object) -> ApplicationPlan:
        received.append(args)
        return ApplicationPlan((), ())

    monkeypatch.setattr(app, "workspace_root", root)
    monkeypatch.setattr(app, f"{command}_fixtures", operation)
    result = CliRunner().invoke(cli, ["fixture", command, "x.yaml", "--env", "test", "--tenant", "fresh"])
    assert result.exit_code == 0, result.output
    assert received[0][4] == "fresh"


@pytest.mark.parametrize(
    "refusal",
    [TenantRefusal("tenant name work is held by 2 open tenants: t_a, t_b"), TenantNameRefused("hub refused name")],
)
@pytest.mark.parametrize("command", ["check", "apply"])
def test_tenant_refusal_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, refusal: ValueError
) -> None:
    def root(_path: Path) -> Path:
        return tmp_path

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise refusal

    monkeypatch.setattr(app, "workspace_root", root)
    monkeypatch.setattr(app, f"{command}_fixtures", refuse)
    result = CliRunner().invoke(cli, ["fixture", command, "x.yaml", "--env", "test", "--tenant", "work"])
    assert result.exit_code == 2
    assert str(refusal) in result.output
