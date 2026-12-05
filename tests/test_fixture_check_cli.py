"""Read-only fixture check reports and refusal boundaries."""

import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from blizzard_mock.mock_data.cli import cli
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, Difference
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot


@pytest.mark.parametrize("report", ["json", "text"])
def test_report_includes_difference_values_and_seconds(monkeypatch: pytest.MonkeyPatch, report: str) -> None:
    plan = ApplicationPlan((), (Difference("source", "work", "locator", "old", "new"),))

    def workspace(_path: Path) -> Path:
        return Path("/workspace")

    def check(*_args: object) -> ApplicationPlan:
        return plan

    monkeypatch.setattr(app, "workspace_root", workspace)
    monkeypatch.setattr(app, "check_fixtures", check)
    result = CliRunner().invoke(cli, ["fixture", "check", "test.yaml", "--env", "test", "--report", report])
    assert result.exit_code == 3
    if report == "json":
        data = json.loads(result.output)
        assert data["unreconciled"] == [
            {"kind": "source", "key": "work", "field": "locator", "env": "old", "fixture": "new"}
        ]
        assert isinstance(data["seconds"], (int, float))
    else:
        assert 'locator (env="old", fixture="new")' in result.output
        assert "Seconds:" in result.output


def test_malformed_ledger_is_safe_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "fixture.yaml"
    path.write_text("fixture: 1\nkind: shell\nname: test\n")
    ledger = tmp_path / "fixtures" / "ledger.db"
    ledger.parent.mkdir()
    ledger.write_bytes(b"not a database")
    before = ledger.read_bytes()
    env = FixtureEnvironment({"BZ_FORGE_PORT": "1235"}, "http://127.0.0.1:1234", "", tmp_path, tmp_path)

    def workspace(_path: Path) -> Path:
        return tmp_path

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def read(*_args: object) -> HubSnapshot:
        return HubSnapshot("t", {"forges": []}, [], {})

    monkeypatch.setattr(app, "workspace_root", workspace)
    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", read)
    result = CliRunner().invoke(cli, ["fixture", "check", str(path), "--env", "test"])
    assert result.exit_code == 2
    assert "cannot read fixture ledger" in result.output
    assert str(ledger) not in result.output
    assert ledger.read_bytes() == before


def test_ledger_exception_does_not_leak_details(monkeypatch: pytest.MonkeyPatch) -> None:
    def workspace(_path: Path) -> Path:
        return Path("/workspace")

    monkeypatch.setattr(app, "workspace_root", workspace)

    def fail(*_args: object) -> None:
        raise sqlite3.DatabaseError("sensitive ledger detail")

    monkeypatch.setattr(app, "check_fixtures", fail)
    result = CliRunner().invoke(cli, ["fixture", "check", "test.yaml", "--env", "test"])
    assert result.exit_code == 2
    assert "cannot read fixture ledger" in result.output
    assert "sensitive" not in result.output
