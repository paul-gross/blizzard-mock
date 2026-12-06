"""Composition checks use only fenced read ports and parse the whole input."""

import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, cast

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from blizzard_mock.mock_data.domain.fixture.application import ApplicationRefusal, Document, Intention
from blizzard_mock.mock_data.domain.fixture.backlog import SeedResult
from blizzard_mock.mock_data.domain.fixture.graph_structure import GraphStructure
from blizzard_mock.mock_data.domain.fixture.persistence import StoreInputs
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord
from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_forge import ForgeRepository
from blizzard_mock.mock_data.internal.fixture_hub import HubRefusal, HubSnapshot, TenantNameRefused
from blizzard_mock.mock_data.internal.fixture_ledger import LedgerEntry
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture


def _env(tmp_path: Path) -> FixtureEnvironment:
    return FixtureEnvironment({}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path)


def _ports(
    resolve: Callable[[str, Path], FixtureEnvironment],
    hub: Callable[[str, str], HubSnapshot],
    ids: Callable[[str, str, set[str]], dict[tuple[str, str], str]],
    write: Callable[[str, str, str, object], None],
    ledger: Callable[[Path, str], app.Ledger],
    **extra: Any,
) -> app.Collaborators:
    """Collaborators over the one tenant ``tenant``, with the real acknowledge and forge."""

    def create(*_args: object) -> str:
        pytest.fail("apply without --tenant created a tenant")

    return app.Collaborators(
        resolve,
        lambda _url: [TenantRecord("tenant", "")],
        lambda _url: [],
        hub,
        ids,
        create,
        write,
        ledger,
        app.migrate_ledger,
        app.acknowledge,
        app.FixtureForge,
        **extra,
    )


def _first_tenant(monkeypatch: pytest.MonkeyPatch, tenant_id: str = "first") -> None:
    def identity(_url: str) -> list[TenantRecord]:
        return [TenantRecord(tenant_id, "")]

    monkeypatch.setattr(app, "read_identity", identity)


def test_garden_preflight_resolves_adopted_person_for_held_closure(tmp_path: Path) -> None:
    from blizzard_mock.mock_data.domain.fixture.persistence import LedgerEntry

    instant = datetime(2026, 1, 1, tzinfo=UTC)
    fixture = tmp_path / "world.yaml"
    fixture.write_text(
        "fixture: 1\nkind: shell\nname: shell\n"
        "people: [{key: alice, username: alice, display_name: Alice, email: alice@example.com, role: admin}]\n"
    )
    garden = tmp_path / "garden.yaml"
    garden.write_text(
        "fixture: 1\nkind: gardening\nname: garden\n"
        "proposals: [{key: p, routine: audit, class: bug, at: now, title: title, body: body, "
        "closure: {kind: passed, by: alice, at: now}}]\n"
    )

    class Store:
        def query_tables(self, columns: Mapping[str, set[str]]) -> dict[str, list[Mapping[str, object]]]:
            data: dict[str, list[Mapping[str, object]]] = {
                "users": [
                    {
                        "id": "user-1",
                        "username": "alice",
                        "display_name": "Alice",
                        "email": "alice@example.com",
                        "created_at": instant,
                    }
                ],
                "garden_proposals": [
                    {
                        "proposal_id": "proposal-1",
                        "project_id": "project-1",
                        "routine_name": "audit",
                        "class": "bug",
                        "title": "title",
                        "body": "body",
                        "created_at": instant,
                    }
                ],
                "garden_proposal_closures": [
                    {
                        "proposal_id": "proposal-1",
                        "closure": "passed",
                        "item_outcome": None,
                        "closed_by": "user-1",
                        "closed_at": instant,
                    }
                ],
            }
            return {key: data[key] for key in columns}

        def query_keyed(
            self, table: str, column: str, keys: Collection[str], required: set[str]
        ) -> list[Mapping[str, object]]:
            return []

        def query_latest_memberships(self) -> list[Mapping[str, object]]:
            return [{"user_id": "user-1", "role": "admin", "set_at": instant, "set_by": "operator"}]

        def query_latest_facts(self, name: str, key: str, required: set[str]) -> list[Mapping[str, object]]:
            return []

        def has_column(self, table: str, column: str) -> bool:
            return True

        def validate_fixture_rows(self, rows: object) -> None:
            pass

    config: dict[str, object] = {
        "version": 3,
        "projects": [{"slug": "alpha"}],
        "routines": [{"slug": "audit", "project": "alpha"}],
    }
    ledger = LedgerEntry("tenant", "proposal", "p", "hub", "proposal-1", None, "done", instant.isoformat())
    ports = app.ReadCollaborators(
        lambda env, workspace: _env(tmp_path),
        lambda url: [TenantRecord("tenant", "")],
        lambda url: [],
        lambda url, tenant: HubSnapshot("tenant", config, [], {}),
        lambda url, tenant, kinds: {("project", "alpha"): "project-1"},
        lambda runtime, first: {("tenant", "proposal", "p", "hub"): ledger},
        app.FixtureForge,
        open_store=lambda env, tenant: app.ReadStoreAccess(Store(), lambda: None),
        read_graphs=lambda url, tenant, names: {},
    )
    plan = app.check_fixtures([fixture, garden], "work", tmp_path, collaborators=ports, now=lambda: instant)
    assert not plan.differences
    assert next(item.action for item in plan.intentions if item.kind == "proposal") == "unchanged"


@pytest.mark.parametrize("boundary", ["after_pending", "after_store_commit", "partial", "revoked", "conflict"])
def test_people_retry_preserves_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    data = tmp_path / "data"
    data.mkdir()
    db = data / "hub.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO tenants VALUES ('tenant', 'Tenant');
            CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT NOT NULL, display_name TEXT NOT NULL,
                                email TEXT, created_at DATETIME NOT NULL);
            CREATE TABLE membership_facts (id INTEGER PRIMARY KEY, tenant_id TEXT NOT NULL,
                user_id TEXT NOT NULL, role TEXT, set_at DATETIME NOT NULL, set_by TEXT NOT NULL);
        """)
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("""fixture: 1
kind: shell
name: test
people: [{key: alice, username: alice, display_name: Alice, email: alice@example.com, role: admin}]
""")

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("tenant", {"version": 3}, [], {})

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    _first_tenant(monkeypatch, "tenant")
    engine_factory = app.create_seed_engine
    disposed: list[bool] = []

    def on_dispose(_engine: Engine) -> None:
        disposed.append(True)

    def factory(url: str) -> Engine:
        engine = engine_factory(url)
        event.listen(engine, "engine_disposed", on_dispose)
        return engine

    monkeypatch.setattr(app, "create_seed_engine", factory)
    collaborators = _ports(resolve, hub, app.read_hub_ids, app.write_hub, app.read_ledger)

    def fail() -> None:
        raise OSError("injected")

    from dataclasses import replace

    hook = "after_pending" if boundary in {"partial", "revoked", "conflict"} else boundary
    with pytest.raises(app.ApplyFailure, match="injected"):
        app.apply_fixtures([fixture], "test", tmp_path, collaborators=replace(collaborators, **{hook: fail}))
    assert disposed == [True]
    pending = app.read_ledger(tmp_path, "tenant")[("tenant", "person", "alice", "hub")]
    assert pending.state == "pending"
    if boundary in {"partial", "revoked", "conflict"}:
        with sqlite3.connect(db) as conn:
            conn.execute(
                "INSERT INTO users VALUES (?, 'alice', 'Alice', 'alice@example.com', ?)",
                ("other" if boundary == "conflict" else pending.minted_id, "2026-01-01 00:00:00"),
            )
            if boundary == "revoked":
                conn.execute(
                    "INSERT INTO membership_facts (tenant_id, user_id, role, set_at, set_by) VALUES (?, ?, NULL, ?, ?)",
                    ("tenant", pending.minted_id, "2026-01-01 00:00:00", "operator"),
                )
    if boundary == "conflict":
        with pytest.raises(ValueError, match=r"reserved identity .* username alice owned by other"):
            app.apply_fixtures([fixture], "test", tmp_path, collaborators=collaborators)
        assert app.read_ledger(tmp_path, "tenant")[("tenant", "person", "alice", "hub")] == pending
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT count(*) FROM membership_facts").fetchone() == (0,)
        return
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=collaborators)
    assert disposed == [True, True]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT id FROM users").fetchall() == [(pending.minted_id,)]
        facts = conn.execute("SELECT user_id, role, set_by FROM membership_facts ORDER BY id").fetchall()
        assert facts == ([(pending.minted_id, None, "operator")] if boundary == "revoked" else []) + [
            (pending.minted_id, "admin", "operator")
        ]
    assert app.read_ledger(tmp_path, "tenant")[("tenant", "person", "alice", "hub")].state == "done"
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=collaborators)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM membership_facts").fetchone() == (2 if boundary == "revoked" else 1,)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM membership_facts")
        conn.execute("DELETE FROM users")
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=collaborators)
    replacement = app.read_ledger(tmp_path, "tenant")[("tenant", "person", "alice", "hub")]
    assert replacement.state == "done"
    assert replacement.minted_id != pending.minted_id
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT id FROM users").fetchall() == [(replacement.minted_id,)]


def test_invitation_relative_times_remain_fixed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    with sqlite3.connect(data / "hub.db") as conn:
        conn.executescript("""
            CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO tenants VALUES ('tenant', 'Tenant');
            CREATE TABLE invitations (invitation_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, email TEXT NOT NULL,
                role TEXT NOT NULL, token_hash TEXT NOT NULL, created_by TEXT NOT NULL,
                created_at DATETIME NOT NULL, expires_at DATETIME NOT NULL);
        """)
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("""fixture: 1
kind: shell
name: test
invitations: [{key: invite, email: USER@example.com, role: guest, at: now, expires: +7d}]
""")

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("tenant", {"version": 3}, [], {})

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    _first_tenant(monkeypatch, "tenant")
    first = datetime(2026, 1, 1, tzinfo=UTC)
    app.apply_fixtures([fixture], "test", tmp_path, now=lambda: first)
    result = app.apply_fixtures([fixture], "test", tmp_path, now=lambda: datetime(2026, 2, 1, tzinfo=UTC))
    assert not result.differences
    assert result.intentions[0].action == "unchanged"
    with sqlite3.connect(data / "hub.db") as conn:
        row = conn.execute("SELECT email, role, token_hash, created_by FROM invitations").fetchone()
        assert row is not None
        assert row[0:2] == ("user@example.com", "guest")
        assert len(row[2]) == 64
        assert row[3] == "operator"
        conn.execute("UPDATE invitations SET created_at = '2020-01-01', expires_at = '2020-01-02'")
    assert not app.apply_fixtures([fixture], "test", tmp_path).differences
    original = app.read_ledger(tmp_path, "tenant")[("tenant", "invitation", "invite", "hub")]
    with sqlite3.connect(data / "hub.db") as conn:
        conn.execute("DELETE FROM invitations")
    app.apply_fixtures([fixture], "test", tmp_path)
    replacement = app.read_ledger(tmp_path, "tenant")[("tenant", "invitation", "invite", "hub")]
    assert replacement.state == "done"
    assert replacement.minted_id != original.minted_id
    fixture.write_text("""fixture: 1
kind: shell
name: test
invitations: [{key: retry, email: retry@example.com, role: guest, at: '2025-01-01T00:00:00Z', expires: +7d}]
""")

    def fail() -> None:
        raise OSError("injected")

    ports = _ports(resolve, hub, app.read_hub_ids, app.write_hub, app.read_ledger, after_pending=fail)
    with pytest.raises(app.ApplyFailure, match="injected"):
        app.apply_fixtures([fixture], "test", tmp_path, now=lambda: first, collaborators=ports)
    pending = app.read_ledger(tmp_path, "tenant")[("tenant", "invitation", "retry", "hub")]
    app.apply_fixtures([fixture], "test", tmp_path, now=lambda: datetime(2026, 2, 1, tzinfo=UTC))
    with sqlite3.connect(data / "hub.db") as conn:
        created = conn.execute(
            "SELECT invitation_id, created_at, expires_at FROM invitations WHERE email = 'retry@example.com'"
        ).fetchone()
    assert created is not None
    assert created[0] == pending.minted_id
    assert created[1].startswith("2025-01-01")
    assert created[2].startswith("2026-01-08")


def test_invitation_expiry_uses_reserved_apply_instant_not_creation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    with sqlite3.connect(data / "hub.db") as conn:
        conn.executescript("""
            CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO tenants VALUES ('tenant', 'Tenant');
            CREATE TABLE invitations (invitation_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, email TEXT NOT NULL,
                role TEXT NOT NULL, token_hash TEXT NOT NULL, created_by TEXT NOT NULL,
                created_at DATETIME NOT NULL, expires_at DATETIME NOT NULL);
        """)
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("""fixture: 1
kind: shell
name: test
invitations: [{key: invite, email: user@example.com, role: guest, at: '2025-01-01T00:00:00Z', expires: +7d}]
""")

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("tenant", {"version": 3}, [], {})

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    _first_tenant(monkeypatch, "tenant")
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    app.apply_fixtures([fixture], "test", tmp_path, now=lambda: instant)
    with sqlite3.connect(data / "hub.db") as conn:
        created, expires = conn.execute("SELECT created_at, expires_at FROM invitations").fetchone()
    assert created.startswith("2025-01-01")
    assert expires.startswith("2026-01-08")


def test_apply_store_ports_are_injected(tmp_path: Path) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("""fixture: 1
kind: shell
name: test
people: [{key: alice, username: alice, display_name: Alice, email: alice@example.com, role: admin}]
""")
    events: list[object] = []

    class Store:
        def query_tables(self, columns: Mapping[str, set[str]]) -> dict[str, list[Mapping[str, object]]]:
            events.append(("read", columns))
            return {}

        def has_column(self, table: str, column: str) -> bool:
            return True

        def query_keyed(
            self, table: str, column: str, keys: Collection[str], required: set[str]
        ) -> list[Mapping[str, object]]:
            return []

        def query_latest_memberships(self) -> list[Mapping[str, object]]:
            return []

        def query_latest_facts(self, name: str, key: str, required: set[str]) -> list[Mapping[str, object]]:
            return []

        def validate_fixture_rows(self, rows: object) -> None:
            events.append("validate")

        def write(self, rows: object) -> None:
            events.append("unexpected direct write")

    fake_store = Store()

    def open_store(environment: FixtureEnvironment, tenant: str) -> app.StoreAccess:
        events.append(("open", tenant, True))
        return app.StoreAccess(fake_store, fake_store, lambda: events.append("close"))

    def write_batch(
        runtime: Path,
        store: app.WriteFixtureStore,
        batch: app.StoreBatch,
        *,
        after_pending: app.Callable[[], None],
        after_store_commit: app.Callable[[], None],
    ) -> None:
        assert store is fake_store
        events.append(("batch", [row.table for row in batch.rows], batch.entries[0].key))

    ports = _ports(
        lambda _name, _workspace: _env(tmp_path),
        lambda _url, _tenant: HubSnapshot("tenant", {"version": 3}, [], {}),
        lambda _url, _tenant, _kinds: {},
        app.write_hub,
        lambda _runtime, _first: {},
        open_write_store=open_store,
        write_batch=write_batch,
    )
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=ports)
    assert events[0] == ("open", "tenant", True)
    assert ("batch", ["users", "membership_facts"], "alice") in events
    assert events[-1] == "close"
    events.clear()
    reads = app.ReadCollaborators(
        ports.resolve_environment,
        ports.read_identity,
        ports.list_tenants,
        ports.read_hub,
        ports.read_hub_ids,
        ports.read_ledger,
        ports.forge,
        lambda _environment, tenant: app.ReadStoreAccess(fake_store, lambda: events.append(("closed", tenant))),
    )
    app.check_fixtures([fixture], "test", tmp_path, collaborators=reads)
    assert events[-1] == ("closed", "tenant")
    assert "validate" in events


def test_check_store_is_read_only_and_engine_disposed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    data.mkdir()
    db = data / "hub.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, name TEXT NOT NULL);
            INSERT INTO tenants VALUES ('tenant', 'Tenant');
            CREATE TABLE invitations (invitation_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, email TEXT NOT NULL,
                role TEXT NOT NULL, token_hash TEXT NOT NULL, created_by TEXT NOT NULL,
                created_at DATETIME NOT NULL, expires_at DATETIME NOT NULL);
        """)
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("""fixture: 1
kind: shell
name: test
invitations: [{key: invite, email: user@example.com, role: guest, at: now}]
""")
    engine_factory = app.create_seed_engine
    disposed: list[bool] = []

    def on_dispose(_engine: Engine) -> None:
        disposed.append(True)

    def factory(url: str) -> Engine:
        engine = engine_factory(url)
        event.listen(engine, "engine_disposed", on_dispose)
        with engine.connect() as conn, pytest.raises(OperationalError, match="readonly"):
            conn.execute(text("INSERT INTO tenants VALUES ('unexpected', 'Unexpected')"))
        return engine

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("tenant", {"version": 3}, [], {})

    monkeypatch.setattr(app, "create_seed_engine", factory)
    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    _first_tenant(monkeypatch, "tenant")
    app.check_fixtures([fixture], "test", tmp_path, now=lambda: datetime(2026, 1, 1, tzinfo=UTC))
    assert disposed == [True]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM tenants").fetchone() == (1,)


@pytest.mark.parametrize("apply", [False, True])
def test_disappearing_database_is_not_recreated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, apply: bool) -> None:
    data = tmp_path / "data"
    data.mkdir()
    db = data / "hub.db"
    db.touch()
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("""fixture: 1
kind: shell
name: test
invitations: [{key: invite, email: user@example.com, role: guest, at: now}]
""")
    engine_factory = app.create_seed_engine
    disposed: list[bool] = []

    def on_dispose(_engine: Engine) -> None:
        disposed.append(True)

    def factory(url: str) -> Engine:
        db.unlink()
        engine = engine_factory(url)
        event.listen(engine, "engine_disposed", on_dispose)
        return engine

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("tenant", {"version": 3}, [], {})

    monkeypatch.setattr(app, "create_seed_engine", factory)
    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_hub", hub)
    _first_tenant(monkeypatch, "tenant")
    operation = app.apply_fixtures if apply else app.check_fixtures
    with pytest.raises(ValueError):
        operation([fixture], "test", tmp_path)
    assert not db.exists()
    assert disposed == [True]
    assert not (tmp_path / "fixtures").exists()


def test_all_files_parsed_before_hub_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a.yaml").write_text("fixture: 1\nkind: shell\nname: test\n")
    (tmp_path / "b.yaml").write_text("not: [valid")

    def resolve(*_args: object) -> FixtureEnvironment:
        return _env(tmp_path)

    def no_read(*_args: object) -> HubSnapshot:
        pytest.fail("hub contacted before parsing")

    monkeypatch.setattr(app, "resolve_environment", resolve)
    monkeypatch.setattr(app, "read_identity", no_read)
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
    _first_tenant(monkeypatch)
    monkeypatch.setattr(app, "read_hub", read)
    with pytest.raises(ValueError, match="forge endpoint"):
        app.check_fixtures([path], "test", tmp_path)
    assert not (tmp_path / "fixtures").exists()


def test_prefixed_plan_reads_ledger_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\n")
    env = _env(tmp_path)
    count: list[int] = []

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3}, [], {})

    def ledger(*_args: object) -> app.Ledger:
        count.append(1)
        return {}

    class Forge:
        def lookup(self, owner: str, name: str) -> None:
            return None

    def forge(*_args: object) -> Forge:
        return Forge()

    monkeypatch.setattr(app, "resolve_environment", resolve)
    _first_tenant(monkeypatch)
    monkeypatch.setattr(app, "read_hub", hub)
    monkeypatch.setattr(app, "read_ledger", ledger)
    monkeypatch.setattr(app, "FixtureForge", forge)
    app.check_fixtures([fixture], "work", tmp_path, "p-")
    assert count == [1]


def test_check_accepts_read_only_ports_without_constructing_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\n")

    class ReadOnlyForge:
        def lookup(self, owner: str, name: str) -> None:
            return None

        def seed_history(self, *_args: object, **_kwargs: object) -> Literal["same"]:
            return "same"

        def seed_batch(self, items: Sequence[Mapping[str, object]], *, check: bool) -> list[SeedResult]:
            assert check
            return [SeedResult(str(item["key"]), True) for item in items if item["op"] != "comment"]

    reads = app.ReadCollaborators(
        lambda _name, _workspace: _env(tmp_path),
        lambda _url: [TenantRecord("tenant", "")],
        lambda _url: [],
        lambda _url, _tenant: HubSnapshot("tenant", {"version": 3}, [], {}),
        lambda _url, _tenant, _kinds: {},
        lambda _runtime, _first: {},
        lambda _environment, _url: ReadOnlyForge(),
    )

    def no_writers() -> app.Collaborators:
        pytest.fail("check constructed write collaborators")

    monkeypatch.setattr(app, "_collaborators", no_writers)
    app.check_fixtures([fixture], "work", tmp_path, "p-", collaborators=reads)
    monkeypatch.setattr(app, "_read_collaborators", lambda: reads)
    app.check_fixtures([fixture], "work", tmp_path, "p-")


def test_stale_ids_adopt_authoritative_record_and_missing_record_recreate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text(
        "fixture: 1\nkind: shell\nname: test\nprojects: [{slug: held, name: Held}, {slug: vanished, name: Vanished}]\n"
    )
    app.acknowledge(tmp_path, "first", "project", "held", "old", minted_id="old-id")
    app.acknowledge(tmp_path, "first", "project", "vanished", "old", minted_id="missing-id")
    env = _env(tmp_path)

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3, "projects": [{"slug": "held", "name": "Held"}]}, [], {})

    def ids(*_args: object) -> dict[tuple[str, str], str]:
        return {("project", "held"): "new-id"}

    monkeypatch.setattr(app, "resolve_environment", resolve)
    _first_tenant(monkeypatch)
    monkeypatch.setattr(app, "read_hub", hub)
    monkeypatch.setattr(app, "read_hub_ids", ids)
    before = (tmp_path / "fixtures" / "ledger.db").read_bytes()
    plan = app.check_fixtures([fixture], "work", tmp_path)
    assert [(i.key, i.action) for i in plan.intentions] == [("held", "adopt"), ("vanished", "create")]
    assert (tmp_path / "fixtures" / "ledger.db").read_bytes() == before


def test_project_resolves_builtin_hub_from_environment_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\nprojects: [{slug: p, name: P, sources: [hub]}]\n")
    env = _env(tmp_path)
    kinds_seen: list[set[str]] = []

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3}, [], {})

    def ids(_url: str, tenant: str, kinds: set[str]) -> dict[tuple[str, str], str]:
        assert tenant == "first"
        kinds_seen.append(kinds)
        return {("source", "hub"): "hub"}

    monkeypatch.setattr(app, "resolve_environment", resolve)
    _first_tenant(monkeypatch)
    monkeypatch.setattr(app, "read_hub", hub)
    monkeypatch.setattr(app, "read_hub_ids", ids)
    result = app.check_fixtures([fixture], "work", tmp_path)
    assert kinds_seen == [{"project", "source"}]
    assert result.intentions[0].value["sources"] == ["hub"]
    assert not (tmp_path / "fixtures").exists()


def test_apply_with_injected_collaborators(tmp_path: Path) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\nprojects: [{slug: p, name: P}]\n")
    events: list[tuple[str, object]] = []
    written = False

    def ids(_url: str, _tenant: str, _kinds: set[str]) -> dict[tuple[str, str], str]:
        return {("project", "p"): "project-id"} if written else {}

    def write(_url: str, _tenant: str, path: str, body: object) -> None:
        nonlocal written
        events.append((path, body))
        written = True

    def ack(
        hub_runtime: Path,
        tenant_id: str,
        kind: str,
        key: str,
        created_at: str,
        store: str = "hub",
        *,
        minted_id: str | None,
        after_ref: int | None = None,
    ) -> None:
        events.append(("ack", (tenant_id, kind, key, created_at, store, minted_id)))

    def no_create(*_args: object) -> str:
        pytest.fail("apply without --tenant created a tenant")

    ports = app.Collaborators(
        lambda _env, _workspace: _env_fixture,
        lambda _url: [TenantRecord("tenant", "")],
        lambda _url: [],
        lambda _url, _tenant: HubSnapshot("tenant", {"version": 3}, [], {}),
        ids,
        no_create,
        write,
        lambda _runtime, _first: {},
        lambda _runtime, _first: None,
        ack,
        app.FixtureForge,
    )
    _env_fixture = _env(tmp_path)
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    plan = app.apply_fixtures([fixture], "work", tmp_path, now=lambda: instant, collaborators=ports)

    assert [(item.key, item.action) for item in plan.intentions] == [("p", "create")]
    assert events == [
        ("/api/config/apply", {"version": 3, "projects": [{"slug": "p", "name": "P"}]}),
        ("ack", ("tenant", "project", "p", instant.isoformat(), "hub", "project-id")),
    ]
    assert not (tmp_path / "fixtures").exists()


_INSTANT = datetime(2026, 1, 1, tzinfo=UTC)


class _Fleet:
    """Recording ports over a hub whose ``tenants`` are open and whose ledger holds ``ledger``.

    A config write mints ``<tenant>/<kind>/<key>`` for every record it carries.
    """

    def __init__(self, tmp_path: Path, tenants: list[TenantRecord], ledger: app.Ledger | None = None) -> None:
        self.environment = _env(tmp_path)
        self.tenants = tenants
        self.ledger = ledger or {}
        self.events: list[tuple[object, ...]] = []
        self.minted: dict[str, dict[tuple[str, str], str]] = {}
        self.refuse_name = False
        self.failing_create: Exception | None = None
        self.refuse_read_of: str | None = None
        self.config: dict[str, object] = {"version": 3}

    def read_identity(self, _url: str) -> list[TenantRecord]:
        return self.tenants[:1]

    def list_tenants(self, _url: str) -> list[TenantRecord]:
        self.events.append(("list_tenants",))
        return self.tenants

    def read_hub(self, _url: str, tenant_id: str) -> HubSnapshot:
        self.events.append(("read_hub", tenant_id))
        if tenant_id == self.refuse_read_of:
            raise HubRefusal("selected tenant lacks required permissions")
        return HubSnapshot(tenant_id, self.config, [], {})

    def read_hub_ids(self, _url: str, tenant_id: str, _kinds: set[str]) -> dict[tuple[str, str], str]:
        self.events.append(("read_hub_ids", tenant_id))
        return self.minted.get(tenant_id, {})

    def create_tenant(self, _url: str, name: str) -> str:
        self.events.append(("create_tenant", name))
        if self.failing_create is not None:
            raise self.failing_create
        if self.refuse_name:
            raise TenantNameRefused(f"hub refused tenant name {name}")
        return "t_new"

    def write_hub(self, _url: str, tenant_id: str, path: str, body: object) -> None:
        self.events.append(("write_hub", tenant_id, path))
        for record in cast(dict[str, list[dict[str, str]]], body).get("projects", []):
            kind, key = "project", record["slug"]
            self.minted.setdefault(tenant_id, {})[(kind, key)] = f"{tenant_id}/{kind}/{key}"

    def read_ledger(self, _runtime: Path, first: str) -> app.Ledger:
        self.events.append(("read_ledger", first))
        return self.ledger

    def migrate_ledger(self, _runtime: Path, first: str) -> None:
        self.events.append(("migrate", first))

    def acknowledge(
        self,
        hub_runtime: Path,
        tenant_id: str,
        kind: str,
        key: str,
        created_at: str,
        store: str = "hub",
        *,
        minted_id: str | None,
        after_ref: int | None = None,
    ) -> None:
        self.events.append(("ack", tenant_id, kind, key, store, minted_id))

    def forge(self, *_args: object) -> app.Forge:
        pytest.fail("unprefixed application reached the forge")

    def collaborators(self) -> app.Collaborators:
        return app.Collaborators(
            lambda _env, _workspace: self.environment,
            self.read_identity,
            self.list_tenants,
            self.read_hub,
            self.read_hub_ids,
            self.create_tenant,
            self.write_hub,
            self.read_ledger,
            self.migrate_ledger,
            self.acknowledge,
            self.forge,
        )

    def reads(self) -> app.ReadCollaborators:
        ports = self.collaborators()
        return app.ReadCollaborators(
            ports.resolve_environment,
            ports.read_identity,
            ports.list_tenants,
            ports.read_hub,
            ports.read_hub_ids,
            ports.read_ledger,
            ports.forge,
        )


_FIRST = TenantRecord("t_first", "default")


def _project_fixture(tmp_path: Path) -> Path:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\nprojects: [{slug: p, name: P}]\n")
    return fixture


def test_check_of_absent_tenant_plans_its_creation_without_creating(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST])

    plan = app.check_fixtures([_project_fixture(tmp_path)], "work", tmp_path, "", "fresh", collaborators=fleet.reads())

    assert plan.intentions[0] == Intention("tenant", "fresh", "create")
    assert [(item.kind, item.key, item.action) for item in plan.intentions[1:]] == [("project", "p", "create")]
    assert fleet.events == [("read_ledger", "t_first"), ("list_tenants",)]


@pytest.mark.parametrize(
    "content",
    [
        "kind: graphs\npackaged: [default]\n",
        "kind: graphs\ngraphs: [{definition: {name: default}}]\n",
        "kind: gardening\nscopes: [{slug: src, project: default}]\n"
        "routines: [{slug: audit, project: default, graph_name: default, default_scope_slug: src}]\n",
    ],
)
def test_absent_tenant_graph_preflight_is_prospective_without_writes(tmp_path: Path, content: str) -> None:
    fixture = tmp_path / "graph.yaml"
    fixture.write_text(f"fixture: 1\nname: test\n{content}")
    fleet = _Fleet(tmp_path, [_FIRST])
    plan = app.check_fixtures([fixture], "work", tmp_path, "", "fresh", collaborators=fleet.reads())
    assert plan.intentions[0] == Intention("tenant", "fresh", "create")
    assert fleet.events == [("read_ledger", "t_first"), ("list_tenants",)]


def test_absent_tenant_still_refuses_known_garden_errors_before_creation(tmp_path: Path) -> None:
    fixture = tmp_path / "garden.yaml"
    fixture.write_text(
        "fixture: 1\nkind: gardening\nname: test\n"
        "routines: [{slug: audit, project: default, graph_name: maybe, default_scope_slug: missing}]\n"
    )
    fleet = _Fleet(tmp_path, [_FIRST])
    with pytest.raises(ApplicationRefusal, match="unresolved scope reference missing"):
        app.apply_fixtures([fixture], "work", tmp_path, "", "fresh", collaborators=fleet.collaborators())
    assert fleet.events == [("read_ledger", "t_first"), ("list_tenants",)]


def test_absent_tenant_missing_packaged_graph_refuses_after_creation(tmp_path: Path) -> None:
    fixture = tmp_path / "graph.yaml"
    fixture.write_text("fixture: 1\nkind: graphs\nname: test\npackaged: [missing]\n")
    fleet = _Fleet(tmp_path, [_FIRST])

    def no_graphs(_url: str, _tenant: str, _names: frozenset[str]) -> dict[str, str]:
        return {}

    ports = replace(fleet.collaborators(), read_graphs=no_graphs)
    with pytest.raises(app.FixtureExit, match="unresolved graph reference missing") as error:
        app.run_fixture_operation(
            lambda paths, env, workspace, prefix, tenant: app.apply_fixtures(
                paths, env, workspace, prefix, tenant, collaborators=ports
            ),
            [fixture],
            "work",
            tmp_path,
            "",
            "fresh",
        )
    assert error.value.code == 4
    assert fleet.events == [
        ("read_ledger", "t_first"),
        ("list_tenants",),
        ("create_tenant", "fresh"),
        ("migrate", "t_first"),
        ("ack", "", "tenant", "fresh", "hub", "t_new"),
    ]


def test_existing_tenant_uses_its_own_graph_inventory(tmp_path: Path) -> None:
    fixture = tmp_path / "graph.yaml"
    fixture.write_text("fixture: 1\nkind: graphs\nname: test\npackaged: [default]\n")
    fleet = _Fleet(tmp_path, [_FIRST, TenantRecord("t_work", "work")])
    calls: list[str] = []

    def graphs(_url: str, tenant: str, _names: frozenset[str]) -> dict[str, str]:
        calls.append(tenant)
        return {"default": ""}

    app.check_fixtures(
        [fixture], "work", tmp_path, "", "work", collaborators=replace(fleet.reads(), read_graphs=graphs)
    )
    assert calls == ["t_work"]


def test_empty_graph_fixture_does_not_block_absent_tenant(tmp_path: Path) -> None:
    fixture = tmp_path / "graph.yaml"
    fixture.write_text("fixture: 1\nkind: graphs\nname: test\n")
    fleet = _Fleet(tmp_path, [_FIRST])
    plan = app.check_fixtures([fixture], "work", tmp_path, "", "fresh", collaborators=fleet.reads())
    assert plan.intentions == (Intention("tenant", "fresh", "create"),)


def test_apply_creates_and_records_absent_tenant_before_planning_and_writing_into_it(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST])

    plan = app.apply_fixtures(
        [_project_fixture(tmp_path)],
        "work",
        tmp_path,
        "",
        "fresh",
        now=lambda: _INSTANT,
        collaborators=fleet.collaborators(),
    )

    assert plan.intentions[0] == Intention("tenant", "fresh", "create")
    assert fleet.events == [
        ("read_ledger", "t_first"),
        ("list_tenants",),
        ("create_tenant", "fresh"),
        ("migrate", "t_first"),
        ("ack", "", "tenant", "fresh", "hub", "t_new"),
        ("read_hub", "t_new"),
        ("read_hub_ids", "t_new"),
        ("write_hub", "t_new", "/api/config/apply"),
        ("read_hub_ids", "t_new"),
        ("ack", "t_new", "project", "p", "hub", "t_new/project/p"),
    ]


def test_apply_into_adopted_tenant_scopes_every_tenant_call_and_ack(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST, TenantRecord("t_work", "work")])

    plan = app.apply_fixtures(
        [_project_fixture(tmp_path)],
        "work",
        tmp_path,
        "",
        "work",
        now=lambda: _INSTANT,
        collaborators=fleet.collaborators(),
    )

    assert plan.intentions[0] == Intention("tenant", "work", "adopt")
    assert ("create_tenant", "work") not in fleet.events
    tenant_calls = [event for event in fleet.events if event[0] in {"read_hub", "read_hub_ids", "write_hub"}]
    assert tenant_calls and all(event[1] == "t_work" for event in tenant_calls)
    assert [event[1:] for event in fleet.events if event[0] == "ack"] == [
        ("", "tenant", "work", "hub", "t_work"),
        ("t_work", "project", "p", "hub", "t_work/project/p"),
    ]


def test_refused_tenant_name_is_a_refusal_not_an_apply_failure(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST])
    fleet.refuse_name = True

    with pytest.raises(TenantNameRefused) as raised:
        app.apply_fixtures(
            [_project_fixture(tmp_path)], "work", tmp_path, "", "Bad Name", collaborators=fleet.collaborators()
        )

    assert not isinstance(raised.value, app.ApplyFailure)
    assert fleet.events[-1] == ("create_tenant", "Bad Name")


def _legacy_entry(kind: str, key: str, minted_id: str) -> app.LedgerEntry:
    return app.LedgerEntry("t_first", kind, key, "hub", minted_id, None, "done", "old")


def test_unchanged_apply_over_legacy_ledger_never_migrates(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST], {("t_first", "project", "p", "hub"): _legacy_entry("project", "p", "p_1")})
    fleet.minted["t_first"] = {("project", "p"): "p_1"}
    fleet.config = {"version": 3, "projects": [{"slug": "p", "name": "P"}]}

    plan = app.apply_fixtures(
        [_project_fixture(tmp_path)], "work", tmp_path, now=lambda: _INSTANT, collaborators=fleet.collaborators()
    )

    assert [(item.key, item.action) for item in plan.intentions] == [("p", "unchanged")]
    assert not [event for event in fleet.events if event[0] in {"migrate", "ack", "write_hub"}]


def test_first_acknowledgement_migrates_the_ledger_once_before_it(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST], {("t_first", "project", "old", "hub"): _legacy_entry("project", "old", "o")})
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\nprojects: [{slug: p, name: P}, {slug: q, name: Q}]\n")

    app.apply_fixtures([fixture], "work", tmp_path, now=lambda: _INSTANT, collaborators=fleet.collaborators())

    writes = [event[0] for event in fleet.events if event[0] in {"migrate", "ack"}]
    assert writes == ["migrate", "ack", "ack"]
    assert ("migrate", "t_first") in fleet.events


def test_refusal_from_the_absent_tenant_plan_leaves_nothing_created_or_recorded(tmp_path: Path) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\nprojects: [{slug: p, name: P, sources: [missing]}]\n")
    fleet = _Fleet(tmp_path, [_FIRST])

    with pytest.raises(ApplicationRefusal, match="unresolved source reference missing"):
        app.apply_fixtures([fixture], "work", tmp_path, "", "fresh", collaborators=fleet.collaborators())

    assert fleet.events == [("read_ledger", "t_first"), ("list_tenants",)]


def test_failed_tenant_creation_is_an_apply_failure(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST])
    fleet.failing_create = HubRefusal("hub request /api/admin/tenants failed (HTTP 500)")

    with pytest.raises(app.ApplyFailure, match="HTTP 500"):
        app.apply_fixtures(
            [_project_fixture(tmp_path)], "work", tmp_path, "", "fresh", collaborators=fleet.collaborators()
        )

    assert ("ack", "", "tenant", "fresh", "hub", "t_new") not in fleet.events


def test_refusal_from_the_second_plan_after_creation_is_an_apply_failure(tmp_path: Path) -> None:
    fleet = _Fleet(tmp_path, [_FIRST])
    fleet.refuse_read_of = "t_new"

    with pytest.raises(app.ApplyFailure, match="lacks required permissions"):
        app.apply_fixtures(
            [_project_fixture(tmp_path)], "work", tmp_path, "", "fresh", collaborators=fleet.collaborators()
        )

    assert ("ack", "", "tenant", "fresh", "hub", "t_new") in fleet.events
    assert not [event for event in fleet.events if event[0] == "write_hub"]


class _EmptyStore:
    def query_latest_facts(self, name: str, key: str, required: set[str]) -> list[Mapping[str, object]]:
        return []

    def query_tables(self, columns: Mapping[str, set[str]]) -> dict[str, list[Mapping[str, object]]]:
        return {name: [] for name in columns}

    def query_keyed(
        self, table: str, column: str, keys: Collection[str], required: set[str]
    ) -> list[Mapping[str, object]]:
        return []

    def query_latest_memberships(self) -> list[Mapping[str, object]]:
        return []

    def has_column(self, table: str, column: str) -> bool:
        return True

    def validate_fixture_rows(self, rows: object) -> None:
        pass


class _SeedForge:
    def __init__(self, held: set[str]) -> None:
        self.held = held
        self.checked: list[list[Mapping[str, object]]] = []

    def lookup(self, owner: str, name: str) -> ForgeRepository | None:
        return ForgeRepository(f"{owner}/{name}", "main") if f"{owner}/{name}" in self.held else None

    def seed_batch(self, items: Sequence[Mapping[str, object]], *, check: bool) -> list[SeedResult]:
        assert check
        self.checked.append(list(items))
        return [
            SeedResult(f"{item['repo']}/{item['name']}" if item["op"] == "label" else str(item["key"]), True)
            for item in items
            if item["op"] != "comment"
        ]

    def seed_history(self, *_args: object, **_kwargs: object) -> Literal["same"]:
        return "same"


_SHELL_AND_BACKLOG = (
    "fixture: 1\nkind: shell\nname: s\n"
    "repositories: [{slug: toy, name: toy, forge: mock, owner: org, repo: toy, base_branch: main, credential: c}]\n"
    "people: [{key: dana, username: dana, display_name: Dana, email: dana@example.test, role: admin}]\n",
    "fixture: 1\nkind: backlog\nname: b\nlabels: [{repo: toy, names: [bug]}]\n"
    "issues: [{key: one, repo: toy, title: T, body: B, labels: [bug], author: dana,"
    " comments: [{author: dana, body: C}]}]\n",
)


@pytest.mark.parametrize(("prefix", "held"), [("", {"org/toy"}), ("p1-", set[str]())])
def test_backlog_is_planned_beside_a_shell_resolving_its_references_in_the_same_apply(
    tmp_path: Path, prefix: str, held: set[str]
) -> None:
    for name, content in zip(("shell.yaml", "backlog.yaml"), _SHELL_AND_BACKLOG, strict=True):
        (tmp_path / name).write_text(content)
    forge = _SeedForge(held)
    reads = app.ReadCollaborators(
        lambda _name, _workspace: _env(tmp_path),
        lambda _url: [TenantRecord("tenant", "")],
        lambda _url: [],
        lambda _url, _tenant: HubSnapshot(
            "tenant", {"version": 3, "forges": [{"slug": "mock"}], "credentials": [{"slug": "c"}]}, [{"slug": "c"}], {}
        ),
        lambda _url, _tenant, _kinds: {},
        lambda _runtime, _first: {},
        lambda _environment, _url: forge,
        lambda _environment, _tenant: app.ReadStoreAccess(_EmptyStore(), lambda: None),
    )

    plan = app.check_fixtures([tmp_path], "work", tmp_path, prefix, collaborators=reads)

    forge_items = [(item.kind, item.key, item.action) for item in plan.intentions if item.kind in {"label", "issue"}]
    assert forge_items == [("label", f"org/{prefix}toy/bug", "create"), ("issue", f"{prefix}one", "create")]
    if prefix:
        assert forge.checked == []
    else:
        [items] = forge.checked
        assert [(item["op"], item.get("author")) for item in items] == [
            ("label", None),
            ("issue", "dana"),
            ("comment", "dana"),
        ]
    assert not (tmp_path / "fixtures").exists()


def test_a_later_slices_field_is_still_refused_before_any_read(tmp_path: Path) -> None:
    fixture = tmp_path / "activity.yaml"
    fixture.write_text("fixture: 1\nkind: activity\nname: g\nevents: [{kind: needs-human, at: now}]\n")
    fleet = _Fleet(tmp_path, [_FIRST])
    with pytest.raises(ApplicationRefusal, match=r"activity.yaml:\d+: events is not yet applied"):
        app.check_fixtures([fixture], "work", tmp_path, collaborators=fleet.reads())
    assert fleet.events == []


def test_store_inputs_carry_ledger_and_written_ids_graph_structures_and_link_instants() -> None:
    created = datetime(2026, 1, 1, tzinfo=UTC)
    linked = datetime(2026, 1, 2, tzinfo=UTC)
    reads: list[tuple[str, str, set[str]]] = []

    class Reader:
        def query_keyed(
            self, table: str, column: str, keys: Collection[str], required: set[str]
        ) -> list[Mapping[str, object]]:
            reads.append((table, column, set(keys)))
            if table == "chunk_work_refs":
                return [
                    {"chunk_id": "ch_fresh", "source": "hub", "ref": "7"},
                    {"chunk_id": "ch_kept", "source": "gh", "ref": "1"},
                ]
            if table == "projects":
                return [{"project_id": "pj", "created_at": created}]
            return [
                {"project_id": "pj", "work_source_id": "ws", "linked": True, "set_at": linked.isoformat()},
                {"project_id": "pj", "work_source_id": "ws", "linked": True, "set_at": "2026-01-03T00:00:00+00:00"},
                {"project_id": "pj", "work_source_id": "ws", "linked": False, "set_at": "2025-01-01T00:00:00+00:00"},
            ]

    structure = GraphStructure("g1", "gated", "n1", (), ())
    asked: list[frozenset[str]] = []

    def structures(url: str, tenant: str, names: frozenset[str]) -> dict[str, GraphStructure]:
        asked.append(names)
        return {"gated": structure}

    def entry(kind: str, key: str, store: str, tenant: str, minted: str) -> LedgerEntry:
        return LedgerEntry(tenant, kind, key, store, minted, None, "done", created.isoformat())

    ledger = {
        ("", "issue", "old", "forge"): entry("issue", "old", "forge", "", "o/r#4"),
        ("", "issue", "bare", "forge"): entry("issue", "bare", "forge", "", "5"),
        ("t", "hub_item", "kept", "hub"): entry("hub_item", "kept", "hub", "t", "ch_kept"),
        ("x", "hub_item", "foreign", "hub"): entry("hub_item", "foreign", "hub", "x", "ch_foreign"),
    }
    documents = [
        Document(
            "a.yaml",
            parse_fixture(
                "fixture: 1\nkind: activity\nname: a\ndefaults: {graph: gated}\n"
                "chunks: [{key: c, work: [old], status: ready}]\n",
                "a.yaml",
                {},
            ),
        )
    ]
    loaded = SimpleNamespace(ledger=ledger, documents=documents, environment=SimpleNamespace(hub_url="http://hub"))

    def open_store(environment: FixtureEnvironment, tenant: str) -> app.ReadStoreAccess:
        return app.ReadStoreAccess(cast(Any, Reader()), lambda: None)

    def hub_ids(url: str, tenant: str, kinds: set[str]) -> dict[tuple[str, str], str]:
        assert kinds == {"project", "source", "urgency"}
        return {("source", "gh"): "ws", ("urgency", "standard"): "ug"}

    collaborators = SimpleNamespace(
        read_graph_structures=structures,
        open_store=open_store,
        read_hub_ids=hub_ids,
    )
    base = StoreInputs("t", created, {}, {}, {("project", "default"): "pj"})

    inputs = app._store_inputs(  # pyright: ignore[reportPrivateUsage]
        base,
        cast(Any, loaded),
        "t",
        "p-",
        {("issue", "new"): "o/r#6", ("hub_item", "fresh"): "ch_fresh"},
        cast(Any, collaborators),
    )

    assert inputs.issue_ids == {"old": "o/r#4", "new": "o/r#6"}
    assert inputs.hub_item_chunks == {"kept": "ch_kept", "fresh": "ch_fresh"}
    assert inputs.hub_item_refs == {"fresh": "7"}
    assert inputs.graphs == {"gated": structure}
    assert asked == [frozenset({"gated"})]
    assert inputs.hub_ids == {("project", "default"): "pj", ("source", "gh"): "ws", ("urgency", "standard"): "ug"}
    assert inputs.project_created == {"pj": created}
    assert inputs.source_links == {("pj", "ws"): linked}
    assert [read[:2] for read in reads] == [
        ("chunk_work_refs", "chunk_id"),
        ("projects", "project_id"),
        ("project_source_link_facts", "project_id"),
    ]
