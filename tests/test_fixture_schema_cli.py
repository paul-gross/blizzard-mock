"""The schema CLI is offline and emits the canonical checkout artifact."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from blizzard_mock.mock_data.cli import cli
from blizzard_mock.mock_data.domain.fixture.schema import serialize_schema

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("DATABASE_URL", "BZ_HUB_URL", "BZ_HUB_RUNTIME", "BZ_RUNNER_RUNTIME", "WINTER_ENV")


def test_schema_offline_without_library(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    expected = (ROOT / "fixtures/schema.json").read_text()
    for name in TARGETS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    for args in (["fixture", "--help"], ["fixture", "schema", "--help"]):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert "schema" in result.output

    def deny_file_access(*args: object, **kwargs: object) -> None:
        raise AssertionError("schema command must not read library files")

    monkeypatch.setattr(Path, "open", deny_file_access)
    monkeypatch.setattr(Path, "read_text", deny_file_access)
    result = runner.invoke(cli, ["fixture", "schema"])
    assert result.exit_code == 0, result.output
    assert result.output == serialize_schema() == expected
    assert isinstance(json.loads(result.output), dict)


def test_fixture_list_remains_unavailable() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["fixture", "list"])
    assert result.exit_code != 0
    assert "not implemented" in result.output.lower()
