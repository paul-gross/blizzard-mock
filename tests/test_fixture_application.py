"""Composition checks use only fenced read ports and parse the whole input."""

from pathlib import Path

import pytest

from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot


def _env(tmp_path: Path) -> FixtureEnvironment:
    return FixtureEnvironment({}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path)


def test_all_files_parsed_before_hub_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.yaml").write_text("fixture: 1\nkind: shell\nname: test\n")
    (tmp_path / "b.yaml").write_text("not: [valid")

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def no_read(*_args: object) -> HubSnapshot:
        pytest.fail("hub contacted before parsing")

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", no_read)
    with pytest.raises(ValueError, match=r"b.yaml"):
        app.check_fixtures([tmp_path], "test", tmp_path)
    assert not (tmp_path / "fixtures").exists()


def test_existing_unsafe_forge_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "shell.yaml"
    path.write_text("fixture: 1\nkind: shell\nname: test\n")
    env = FixtureEnvironment({"BZ_FORGE_PORT": "1235"}, "http://127.0.0.1:1234", "", tmp_path, tmp_path)

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def read(*_args: object) -> HubSnapshot:
        return HubSnapshot("t", {"forges": [{"api_base": "http://example.com"}]}, [], {})

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", read)
    with pytest.raises(ValueError, match="forge endpoint"):
        app.check_fixtures([path], "test", tmp_path)
    assert not (tmp_path / "fixtures").exists()
