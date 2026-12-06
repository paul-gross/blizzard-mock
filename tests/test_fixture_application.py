"""Composition checks use only fenced read ports and parse the whole input."""

import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from blizzard_mock.mock_data.internal import fixture_application as app
from blizzard_mock.mock_data.internal.fixture_environment import FixtureEnvironment
from blizzard_mock.mock_data.internal.fixture_hub import HubSnapshot


def _env(tmp_path: Path) -> FixtureEnvironment:
    return FixtureEnvironment({}, "http://127.0.0.1:1234", "http://127.0.0.1:1235", tmp_path, tmp_path)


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
    engine_factory = app.create_seed_engine
    disposed: list[bool] = []

    def on_dispose(_engine: Engine) -> None:
        disposed.append(True)

    def factory(url: str) -> Engine:
        engine = engine_factory(url)
        event.listen(engine, "engine_disposed", on_dispose)
        return engine

    monkeypatch.setattr(app, "create_seed_engine", factory)
    collaborators = app.Collaborators(
        resolve, hub, app.read_hub_ids, app.write_hub, app.read_ledger, app.acknowledge, app.FixtureForge
    )

    def fail() -> None:
        raise OSError("injected")

    from dataclasses import replace

    hook = "after_pending" if boundary in {"partial", "revoked", "conflict"} else boundary
    with pytest.raises(app.ApplyFailure, match="injected"):
        app.apply_fixtures([fixture], "test", tmp_path, collaborators=replace(collaborators, **{hook: fail}))
    assert disposed == [True]
    pending = app.read_ledger(tmp_path)[("person", "alice", "hub")]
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
        assert app.read_ledger(tmp_path)[("person", "alice", "hub")] == pending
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
    assert app.read_ledger(tmp_path)[("person", "alice", "hub")].state == "done"
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=collaborators)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM membership_facts").fetchone() == (2 if boundary == "revoked" else 1,)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM membership_facts")
        conn.execute("DELETE FROM users")
    app.apply_fixtures([fixture], "test", tmp_path, collaborators=collaborators)
    replacement = app.read_ledger(tmp_path)[("person", "alice", "hub")]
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
    original = app.read_ledger(tmp_path)[("invitation", "invite", "hub")]
    with sqlite3.connect(data / "hub.db") as conn:
        conn.execute("DELETE FROM invitations")
    app.apply_fixtures([fixture], "test", tmp_path)
    replacement = app.read_ledger(tmp_path)[("invitation", "invite", "hub")]
    assert replacement.state == "done"
    assert replacement.minted_id != original.minted_id
    fixture.write_text("""fixture: 1
kind: shell
name: test
invitations: [{key: retry, email: retry@example.com, role: guest, at: '2025-01-01T00:00:00Z', expires: +7d}]
""")

    def fail() -> None:
        raise OSError("injected")

    ports = app.Collaborators(
        resolve,
        hub,
        app.read_hub_ids,
        app.write_hub,
        app.read_ledger,
        app.acknowledge,
        app.FixtureForge,
        after_pending=fail,
    )
    with pytest.raises(app.ApplyFailure, match="injected"):
        app.apply_fixtures([fixture], "test", tmp_path, now=lambda: first, collaborators=ports)
    pending = app.read_ledger(tmp_path)[("invitation", "retry", "hub")]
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

        def query_latest_memberships(self) -> list[Mapping[str, object]]:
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

    ports = app.Collaborators(
        lambda _name, _workspace: _env(tmp_path),
        lambda _url: HubSnapshot("tenant", {"version": 3}, [], {}),
        lambda _url, _tenant, _kinds: {},
        app.write_hub,
        lambda _runtime: {},
        app.acknowledge,
        app.FixtureForge,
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


def test_prefixed_plan_reads_ledger_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixture = tmp_path / "shell.yaml"
    fixture.write_text("fixture: 1\nkind: shell\nname: test\n")
    env = _env(tmp_path)
    count: list[int] = []

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3}, [], {})

    def ledger(*_args: object) -> dict[tuple[str, str, str], app.LedgerEntry]:
        count.append(1)
        return {}

    class Forge:
        def lookup(self, owner: str, name: str) -> None:
            return None

    def forge(*_args: object) -> Forge:
        return Forge()

    monkeypatch.setattr(app, "resolve_environment", resolve)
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

    reads = app.ReadCollaborators(
        lambda _name, _workspace: _env(tmp_path),
        lambda _url: HubSnapshot("tenant", {"version": 3}, [], {}),
        lambda _url, _tenant, _kinds: {},
        lambda _runtime: {},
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
    app.acknowledge(tmp_path, "project", "held", "old", minted_id="old-id")
    app.acknowledge(tmp_path, "project", "vanished", "old", minted_id="missing-id")
    env = _env(tmp_path)

    def resolve(*_args: object) -> FixtureEnvironment:
        return env

    def hub(*_args: object) -> HubSnapshot:
        return HubSnapshot("first", {"version": 3, "projects": [{"slug": "held", "name": "Held"}]}, [], {})

    def ids(*_args: object) -> dict[tuple[str, str], str]:
        return {("project", "held"): "new-id"}

    monkeypatch.setattr(app, "resolve_environment", resolve)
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

    def ack(hub_runtime: Path, kind: str, key: str, created_at: str, store: str = "hub", *, minted_id: str) -> None:
        events.append(("ack", (kind, key, created_at, store, minted_id)))

    ports = app.Collaborators(
        lambda _env, _workspace: _env_fixture,
        lambda _url: HubSnapshot("tenant", {"version": 3}, [], {}),
        ids,
        write,
        lambda _runtime: {},
        ack,
        app.FixtureForge,
    )
    _env_fixture = _env(tmp_path)
    instant = datetime(2026, 1, 1, tzinfo=UTC)
    plan = app.apply_fixtures([fixture], "work", tmp_path, now=lambda: instant, collaborators=ports)

    assert [(item.key, item.action) for item in plan.intentions] == [("p", "create")]
    assert events == [
        ("/api/config/apply", {"version": 3, "projects": [{"slug": "p", "name": "P"}]}),
        ("ack", ("project", "p", instant.isoformat(), "hub", "project-id")),
    ]
    assert not (tmp_path / "fixtures").exists()
