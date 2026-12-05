"""Fixture CLI exit and report contract."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from blizzard_mock.mock_data.cli import cli
from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, Difference, Intention
from blizzard_mock.mock_data.internal import fixture_application as app


def test_apply_reports_differences(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plan = ApplicationPlan((Intention("forge", "f", "create"),), (Difference("source", "s", "locator", "a", "b"),))

    def root(_path: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(app, "workspace_root", root)

    def apply(*_args: object) -> ApplicationPlan:
        return plan

    monkeypatch.setattr(app, "apply_fixtures", apply)
    result = CliRunner().invoke(cli, ["fixture", "apply", "x.yaml", "--env", "test", "--report", "json"])
    assert result.exit_code == 3
    assert json.loads(result.output)["unreconciled"][0]["field"] == "locator"


def test_apply_write_failure_exit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def root(_path: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(app, "workspace_root", root)

    def fail(*_args: object) -> None:
        raise app.ApplyFailure("write failed")

    monkeypatch.setattr(app, "apply_fixtures", fail)
    result = CliRunner().invoke(cli, ["fixture", "apply", "x.yaml", "--env", "test"])
    assert result.exit_code == 4
