"""Unsafe or unsupported complete inputs do not contact a target or create a ledger."""

from pathlib import Path

import pytest

from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord
from blizzard_mock.mock_data.internal import fixture_application
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot


def test_unsafe_forge_is_refused_before_any_hub_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text(
        "fixture: 1\nkind: shell\nname: bad\nforges:\n"
        "  - {slug: mock, kind: github, api_base: 'http://127.0.0.1:9999'}\n"
    )
    target = FixtureEnvironment(
        {"BZ_FORGE_PORT": "1235"}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path
    )
    calls: list[str] = []

    def resolve(_env: str, _workspace: Path) -> FixtureEnvironment:
        return target

    def hub(url: str, *_tenant: str) -> None:
        calls.append(url)
        pytest.fail("unsafe input reached hub")

    monkeypatch.setattr(fixture_application, "resolve_environment", resolve)
    monkeypatch.setattr(fixture_application, "read_identity", hub)
    monkeypatch.setattr(fixture_application, "read_hub", hub)
    with pytest.raises(ValueError, match=r"shell.yaml:5: unsafe forge endpoint"):
        fixture_application.check_fixtures([fixture], "work", tmp_path)
    assert calls == []
    assert not (tmp_path / "fixtures").exists()


def test_unsupported_second_file_is_refused_before_any_hub_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.yaml").write_text("fixture: 1\nkind: shell\nname: safe\n")
    (tmp_path / "b.yaml").write_text(
        "fixture: 1\nkind: activity\nname: unapplied\ngenerate: {count: 3, over: 1d, severities: {info: 1.0}}\n"
    )
    target = FixtureEnvironment(
        {"BZ_FORGE_PORT": "1235"}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path
    )
    calls: list[str] = []

    def resolve(_env: str, _workspace: Path) -> FixtureEnvironment:
        return target

    def hub(url: str, *_tenant: str) -> None:
        calls.append(url)
        pytest.fail("unsupported input reached hub")

    monkeypatch.setattr(fixture_application, "resolve_environment", resolve)
    monkeypatch.setattr(fixture_application, "read_identity", hub)
    monkeypatch.setattr(fixture_application, "read_hub", hub)
    with pytest.raises(ValueError, match=r"b.yaml:4: generate is not yet applied"):
        fixture_application.check_fixtures([tmp_path], "work", tmp_path)
    assert calls == []
    assert not (tmp_path / "fixtures").exists()


def test_shell_check_with_missing_ledger_never_opens_a_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: empty\n")
    target = FixtureEnvironment(
        {"BZ_FORGE_PORT": "1235"}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path
    )

    def resolve(_env: str, _workspace: Path) -> FixtureEnvironment:
        return target

    def identity(_url: str) -> list[TenantRecord]:
        return [TenantRecord("first", "")]

    def hub(_url: str, _tenant: str) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3}, [], {})

    def deny_store(*_args: object, **_kwargs: object) -> None:
        pytest.fail("shell planning opened a SQLite connection")

    monkeypatch.setattr(fixture_application, "resolve_environment", resolve)
    monkeypatch.setattr(fixture_application, "read_identity", identity)
    monkeypatch.setattr(fixture_application, "read_hub", hub)
    monkeypatch.setattr("sqlite3.connect", deny_store)
    plan = fixture_application.check_fixtures([fixture], "work", tmp_path)
    assert not plan.intentions
    assert not (tmp_path / "fixtures").exists()
