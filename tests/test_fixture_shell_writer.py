"""Shell writer commits only after planning and acknowledges confirmed effects."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from blizzard_mock.mock_data.domain.fixture.application import ApplicationPlan, Intention
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord, TenantSelection
from blizzard_mock.mock_data.internal import fixture_application as app


def _stage(monkeypatch: pytest.MonkeyPatch, env: SimpleNamespace, prepare: Callable[..., SimpleNamespace]) -> None:
    """Load ``env`` targeting its first tenant, and plan with ``prepare``."""
    loaded = SimpleNamespace(
        environment=env,
        documents=[],
        first=TenantRecord("first", ""),
        ledger={},
        selection=TenantSelection(None, "first", "first"),
    )

    def load(*_args: object) -> SimpleNamespace:
        return loaded

    monkeypatch.setattr(app, "_load", load)
    monkeypatch.setattr(app, "_plan", prepare)


def test_write_order_and_retry_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = SimpleNamespace(hub_url="http://localhost:1", hub_runtime=tmp_path)

    plan = ApplicationPlan(
        (
            Intention("secret", "s", "create", {"name": "s", "value": "hidden"}),
            Intention("forge", "f", "create", {"slug": "f"}),
        ),
        (),
    )

    def prepare(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(plan=plan, identities={}, repositories=(), store=None, close=lambda: None)

    _stage(monkeypatch, env, prepare)
    calls: list[tuple[str, str]] = []

    def write(_url: str, tenant: str, path: str, _body: object) -> None:
        calls.append((tenant, path))
        if path == "/api/config/apply":
            raise ValueError("refused")

    monkeypatch.setattr(app, "write_hub", write)
    with pytest.raises(app.ApplyFailure):
        app.apply_fixtures([], "test", tmp_path, now=lambda: datetime(2024, 1, 1, tzinfo=UTC))
    assert calls == [("first", "/api/secrets"), ("first", "/api/config/apply")]
    assert ("first", "secret", "s", "hub") in app.read_ledger(tmp_path, "first")
    assert app.read_ledger(tmp_path, "first")[("first", "secret", "s", "hub")].created_at == "2024-01-01T00:00:00+00:00"
    assert ("first", "forge", "f", "hub") not in app.read_ledger(tmp_path, "first")
    assert b"hidden" not in (tmp_path / "fixtures" / "ledger.db").read_bytes()


def test_confirmed_forge_row_is_not_rewritten(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = SimpleNamespace(hub_url="http://localhost:1", hub_runtime=tmp_path, forge_url="http://localhost:2")
    item = Intention("repository", "p-r", "unchanged", context={"owner": "o", "repo": "r", "base_branch": "main"})
    plan = ApplicationPlan((item,), ())
    app.acknowledge(tmp_path, "", "repository", "p-r", "2024", store="forge", minted_id="o/r")
    ledger = tmp_path / "fixtures" / "ledger.db"
    before = ledger.read_bytes()

    def prepare(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            plan=plan, identities={}, repositories=((item, True, True),), store=None, close=lambda: None
        )

    _stage(monkeypatch, env, prepare)

    def forge(*_args: object) -> object:
        return object()

    monkeypatch.setattr(app, "FixtureForge", forge)
    app.apply_fixtures([], "test", tmp_path, "p-")
    assert ledger.read_bytes() == before


def test_differing_adoption_records_identity_without_changing_hub(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = SimpleNamespace(hub_url="http://localhost:1", hub_runtime=tmp_path)
    intentions = (
        Intention("credential", "legacy", "adopt"),
        Intention("credential", "legacy", "unreconciled"),
    )

    def prepare(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            plan=ApplicationPlan(intentions, ()),
            identities={("credential", "legacy"): "cred-123"},
            repositories=(),
            store=None,
            close=lambda: None,
        )

    def write(*_args: object) -> None:
        pytest.fail("adopting an existing record must not write to the hub")

    _stage(monkeypatch, env, prepare)
    monkeypatch.setattr(app, "write_hub", write)
    app.apply_fixtures([], "test", tmp_path, now=lambda: datetime(2024, 1, 1, tzinfo=UTC))
    entry = app.read_ledger(tmp_path, "first")[("first", "credential", "legacy", "hub")]
    assert entry.minted_id == "cred-123"
    assert entry.state == "done"
    assert entry.created_at == "2024-01-01T00:00:00+00:00"


def test_secrets_one_each_one_config_default_edit_and_no_repeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = SimpleNamespace(hub_url="http://localhost:1", hub_runtime=tmp_path)
    plan = ApplicationPlan(
        (
            Intention("secret", "a", "create", {"name": "a", "value": "one"}),
            Intention("secret", "b", "create", {"name": "b", "value": "two"}),
            Intention("project", "default", "adopt-default", {"slug": "default", "name": "Fixture"}),
            Intention("forge", "mock", "create", {"slug": "mock", "kind": "github", "api_base": "http://localhost:2"}),
        ),
        (),
    )
    current = [plan]

    def prepare(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(plan=current[0], identities={}, repositories=(), store=None, close=lambda: None)

    calls: list[tuple[str, str, object]] = []

    def write(_url: str, tenant: str, path: str, body: object) -> None:
        calls.append((tenant, path, body))

    def ids(_url: str, tenant: str, _kinds: object) -> dict[tuple[str, str], str]:
        assert tenant == "first"
        return {("project", "default"): "p_real", ("forge", "mock"): "f_real"}

    _stage(monkeypatch, env, prepare)
    monkeypatch.setattr(app, "write_hub", write)
    monkeypatch.setattr(app, "read_hub_ids", ids)
    app.apply_fixtures([], "work", tmp_path)
    assert [(tenant, path) for tenant, path, _ in calls] == [
        ("first", "/api/secrets"),
        ("first", "/api/secrets"),
        ("first", "/api/config/apply"),
    ]
    assert calls[2][2] == {
        "version": 3,
        "projects": [{"slug": "default", "name": "Fixture"}],
        "forges": [{"slug": "mock", "kind": "github", "api_base": "http://localhost:2"}],
    }
    entries = app.read_ledger(tmp_path, "first")
    assert entries[("first", "project", "default", "hub")].minted_id == "p_real"
    assert entries[("first", "forge", "mock", "hub")].minted_id == "f_real"
    ledger = tmp_path / "fixtures" / "ledger.db"
    before = ledger.read_bytes()
    current[0] = ApplicationPlan(tuple(Intention(i.kind, i.key, "unchanged") for i in plan.intentions), ())
    calls.clear()
    app.apply_fixtures([], "work", tmp_path)
    assert calls == []
    assert ledger.read_bytes() == before


def test_forge_missing_recreated_and_acknowledged_by_full_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = SimpleNamespace(hub_url="http://localhost:1", hub_runtime=tmp_path, forge_url="http://localhost:2")
    item = Intention("repository", "p-r", "unchanged", context={"owner": "org", "repo": "p-r", "base_branch": "main"})
    app.acknowledge(tmp_path, "", "repository", "p-r", "old", store="forge", minted_id="org/p-r")
    created: list[tuple[str, str, str, datetime]] = []

    class Forge:
        def create(self, owner: str, name: str, branch: str, *, at: datetime) -> None:
            created.append((owner, name, branch, at))

    def forge(*_args: object) -> Forge:
        return Forge()

    def prepare(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            plan=ApplicationPlan((item,), ()),
            identities={},
            repositories=((item, False, False),),
            store=None,
            close=lambda: None,
        )

    _stage(monkeypatch, env, prepare)
    monkeypatch.setattr(app, "FixtureForge", forge)
    instant = datetime(2024, 2, 1, tzinfo=UTC)
    app.apply_fixtures([], "work", tmp_path, "p-", now=lambda: instant)
    assert created == [("org", "p-r", "main", instant)]
    entry = app.read_ledger(tmp_path, "first")[("", "repository", "p-r", "forge")]
    assert entry.minted_id == "org/p-r"
    assert entry.created_at == instant.isoformat()
