"""The SQLAlchemy reflection adapter — the ``ISeedStore`` implementation.

Reflects the target store's live schema once per invocation (never imports
``blizzard``), and writes every row in a single FK-safe transaction — parents
before children. Rows are stamped with the store's tenant and its project — or, in a
runner store, its runner, and each outbox row its next counted ``seq`` — first,
then the drift guard runs; both rule sets live in the domain.
"""

from __future__ import annotations

import importlib
import random
import sqlite3
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from itertools import groupby
from typing import Any, cast

from sqlalchemy import (
    Column,
    Engine,
    Integer,
    MetaData,
    Table,
    and_,
    create_engine,
    delete,
    event,
    false,
    func,
    insert,
    not_,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.dml import Delete
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from blizzard_mock.clock import SystemClock
from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.ids import SCOPE_PREFIX, mint
from blizzard_mock.mock_data.domain.schema_contract import (
    GUIDE,
    ReflectedColumn,
    ReflectedTable,
    SchemaDriftError,
    check_drift,
)
from blizzard_mock.mock_data.domain.seeding import (
    CLEAR_EVERYTHING,
    FACT_COUNTERS_TABLE,
    FACT_SEQ_COLUMN,
    HUB_EVENT_LOG_TABLE,
    HUB_GLOBAL_TABLES,
    NEXT_REF_COLUMN,
    OUTBOX_COUNTERS_TABLE,
    OUTBOX_LANES,
    OUTBOX_SEQ_COLUMN,
    PROJECTS_TABLE,
    RUNNER_COLUMN,
    RUNNER_IDENTITY_TABLE,
    RUNNER_REGISTRATIONS_TABLE,
    TENANT_COLUMN,
    TENANTS_TABLE,
    WORK_ITEM_SEQUENCE_TABLE,
    ISeedStore,
    KeepRule,
    ProjectRecord,
    ProjectResolutionError,
    ResetBoundary,
    ResetSummary,
    RunnerResolutionError,
    SeedIntegrityError,
    TenantRecord,
    TenantResolutionError,
    assign_outbox_seqs,
    needs_fact_seq,
    needs_project,
    require_runner,
    resolve_project,
    resolve_tenant,
    stamp_rows,
)
from blizzard_mock.mock_data.internal.runtime_config import read_identity_runner_id

# A live daemon may hold the same sqlite file open — set a busy timeout so a
# lock waits rather than immediately raising (pinned by tests/test_pin_mock.py).
_SQLITE_BUSY_TIMEOUT_SECONDS = 30.0

#: Alembic's own bookkeeping table. ``reset`` must never touch it — deleting
#: it breaks the next daemon migrate (pinned by tests/test_mock_data_reflected_store.py).
_MIGRATION_TRACKING_TABLE = "alembic_version"
_BATCH_PARAMETER_LIMIT = 900


def _insert_batches(conn: Connection, table: Table, rows: Sequence[FactRow], parameter_limit: int) -> None:
    """Insert consecutive rows with identical column sets without replacing omitted values with NULL."""
    for _, group in groupby(rows, key=lambda row: frozenset(row.values)):
        values = [dict(row.values) for row in group]
        if not values[0]:
            for value in values:
                conn.execute(insert(table).values(**value))
            continue
        size = max(1, parameter_limit // len(values[0]))
        for start in range(0, len(values), size):
            conn.execute(insert(table).values(values[start : start + size]))


def _enable_sqlite_foreign_keys(dbapi_connection: Any, connection_record: Any) -> None:
    """Turn on FK enforcement for this sqlite connection — off by default per connection,
    unlike postgres. Without it an orphan ``--chunk``/``--runner-id`` lands silently
    instead of raising the ``IntegrityError`` :func:`ReflectedStore.write` translates into
    a :class:`SeedIntegrityError` (pinned by tests/test_mock_data_reflected_store.py::
    test_write_rejects_a_dangling_foreign_key)."""
    del connection_record
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def create_seed_engine(url: str) -> Engine:
    """Build the engine this tool writes through, sqlite-safe against a live daemon."""
    connect_args: dict[str, object] = {}
    is_sqlite = url.startswith("sqlite")
    if is_sqlite:
        connect_args["timeout"] = _SQLITE_BUSY_TIMEOUT_SECONDS
    engine = create_engine(url, connect_args=connect_args)
    if is_sqlite:
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


#: The hub's schema module, read for its declared ``GLOBAL_TABLES`` when installed alongside.
_HUB_SCHEMA_MODULE = "blizzard.hub.store.schema"


def hub_global_tables() -> frozenset[str]:
    """The hub's global tables: its schema module's ``GLOBAL_TABLES`` when that module is
    importable and declares them, else the list this tool keeps in step by hand."""
    try:
        schema = importlib.import_module(_HUB_SCHEMA_MODULE)
    except ImportError:
        return HUB_GLOBAL_TABLES
    declared = getattr(schema, "GLOBAL_TABLES", None)
    if not isinstance(declared, (set, frozenset)):
        return HUB_GLOBAL_TABLES
    return frozenset(str(name) for name in cast("frozenset[object]", declared))


def is_runner_registered(engine: Engine, runner_id: str) -> bool:
    """Whether a hub store's ``runner_registrations`` holds ``runner_id`` as registered — read directly,
    across every tenant, since a registration is not a tenant's row."""
    meta = MetaData()
    meta.reflect(bind=engine, only=[RUNNER_REGISTRATIONS_TABLE])
    registrations = meta.tables[RUNNER_REGISTRATIONS_TABLE]
    stmt = select(registrations.c.runner_id).where(
        registrations.c.runner_id == runner_id, registrations.c.registered_at.is_not(None)
    )
    with engine.connect() as conn:
        return conn.execute(stmt).first() is not None


def _is_autoincrement_pk(column: Column[Any], table: Table) -> bool:
    if not column.primary_key:
        return False
    pk_columns = list(table.primary_key.columns)
    if len(pk_columns) != 1 or pk_columns[0].name != column.name:
        return False  # a composite primary key never autoincrements
    if column.autoincrement is False:
        return False
    return isinstance(column.type, Integer)


def _snapshot(meta: MetaData) -> dict[str, ReflectedTable]:
    """A schema-agnostic snapshot of ``meta`` — what the domain drift guard compares against."""
    snapshot: dict[str, ReflectedTable] = {}
    for table in meta.tables.values():
        columns = {
            column.name: ReflectedColumn(
                name=column.name,
                nullable=bool(column.nullable),
                has_default=column.default is not None or column.server_default is not None,
                is_autoincrement_pk=_is_autoincrement_pk(column, table),
            )
            for column in table.columns
        }
        snapshot[table.name] = ReflectedTable(name=table.name, columns=columns)
    return snapshot


def _kept_column(table: Table, name: str) -> Column[Any]:
    """``table``'s column ``name``, which a keep rule reads."""
    if name not in table.c:
        raise SchemaDriftError(
            f"schema drift: table {table.name!r} has no column(s) {[name]} to tell the rows a reset keeps — see {GUIDE}"
        )
    return table.c[name]


def _kept_predicate(table: Table, meta: MetaData, boundary: ResetBoundary) -> ColumnElement[bool]:
    """Matches the rows of ``table`` that any of its keep rules keeps."""
    return or_(false(), *(_rule_predicate(table, rule, meta, boundary) for rule in boundary.kept_rows[table.name]))


def _rule_predicate(table: Table, rule: KeepRule, meta: MetaData, boundary: ResetBoundary) -> ColumnElement[bool]:
    conditions: list[ColumnElement[bool]] = [_kept_column(table, name) == value for name, value in rule.equals.items()]
    for reference in rule.references:
        column = _kept_column(table, reference.column)
        referenced = meta.tables.get(reference.table)
        if referenced is None:
            conditions.append(false())
            continue
        # Select the referenced table's *kept* rows, not its live ones, so what is kept never
        # depends on which table the reset has deleted from already.
        kept = select(_kept_column(referenced, reference.in_column))
        if referenced.name not in boundary.kept_tables:
            kept = kept.where(_kept_predicate(referenced, meta, boundary))
        conditions.append(column.in_(kept))
    return and_(true(), *conditions)


def _delete_outside(table: Table, meta: MetaData, boundary: ResetBoundary) -> Delete:
    """A delete of ``table``'s every row but those ``boundary``'s rules keep."""
    if table.name not in boundary.kept_rows:
        return delete(table)
    return delete(table).where(not_(_kept_predicate(table, meta, boundary)))


def _allocate_outbox_seqs(conn: Connection, meta: MetaData, rows: Sequence[FactRow]) -> list[FactRow]:
    """``rows`` with each outbox row's ``seq`` drawn from the store's ``outbox_counters``, whose rows
    advance in ``conn``'s transaction. A store without the table keeps its autoincrement ``seq``.
    The count resumes from the greater of the counter and the lane's highest ``seq`` held."""
    counters = meta.tables.get(OUTBOX_COUNTERS_TABLE)
    if counters is None:
        return list(rows)
    lane_tables = {lane: meta.tables[name] for name, lane in OUTBOX_LANES.items() if name in meta.tables}

    def last_issued(runner_id: str, lane: str) -> int:
        key = (counters.c.runner_id == runner_id) & (counters.c.lane == lane)
        locked = conn.execute(update(counters).where(key).values(last_seq=counters.c.last_seq))
        if not locked.rowcount:
            try:
                with conn.begin_nested():
                    conn.execute(insert(counters).values(runner_id=runner_id, lane=lane, last_seq=0))
            except IntegrityError:
                conn.execute(update(counters).where(key).values(last_seq=counters.c.last_seq))
        counted = conn.execute(
            select(counters.c.last_seq).where(counters.c.runner_id == runner_id, counters.c.lane == lane)
        ).scalar()
        table = lane_tables.get(lane)
        held = (
            conn.execute(
                select(func.max(table.c[OUTBOX_SEQ_COLUMN])).where(table.c[RUNNER_COLUMN] == runner_id)
            ).scalar()
            if table is not None
            else None
        )
        return max(int(counted or 0), int(held or 0))

    keys = sorted(
        {
            (str(row.values[RUNNER_COLUMN]), OUTBOX_LANES[row.table])
            for row in rows
            if row.table in OUTBOX_LANES and row.values.get(RUNNER_COLUMN) is not None
        }
    )
    starts = {key: last_issued(*key) for key in keys}
    assigned, issued = assign_outbox_seqs(rows, lambda runner_id, lane: starts[(runner_id, lane)])
    for (runner_id, lane), last_seq in issued.items():
        key = (counters.c.runner_id == runner_id) & (counters.c.lane == lane)
        conn.execute(update(counters).where(key).values(last_seq=last_seq))
    return assigned


def _allocate_fact_seqs(
    conn: Connection, meta: MetaData, schema: Mapping[str, ReflectedTable], rows: Sequence[FactRow]
) -> list[FactRow]:
    """``rows`` with each sequenced fact row's ``seq`` drawn, in row order, from the store's ``fact_counters``: one
    reservation per runner, advanced in ``conn``'s transaction. A store without the table is left as composed."""
    counters = meta.tables.get(FACT_COUNTERS_TABLE)
    if counters is None:
        return list(rows)
    needed = Counter(str(row.values[RUNNER_COLUMN]) for row in rows if needs_fact_seq(row, schema))
    following: dict[str, int] = {}
    for runner_id, count in sorted(needed.items()):
        key = counters.c.runner_id == runner_id
        advanced = conn.execute(update(counters).where(key).values(last_seq=counters.c.last_seq + count))
        if not advanced.rowcount:
            conn.execute(insert(counters).values(runner_id=runner_id, last_seq=count))
        last = conn.execute(select(counters.c.last_seq).where(key)).scalar()
        following[runner_id] = int(last or 0) - count + 1
    assigned: list[FactRow] = []
    for row in rows:
        if not needs_fact_seq(row, schema):
            assigned.append(row)
            continue
        runner_id = str(row.values[RUNNER_COLUMN])
        assigned.append(FactRow(table=row.table, values={**row.values, FACT_SEQ_COLUMN: following[runner_id]}))
        following[runner_id] += 1
    return assigned


def _reset_to(conn: Connection, meta: MetaData, boundary: ResetBoundary) -> ResetSummary:
    """Delete every row of ``meta``'s tables ``boundary`` does not keep, children before parents (FK-safe)."""
    boundary = boundary.for_store(meta.tables.keys())
    tables = [table for table in meta.sorted_tables if table.name != _MIGRATION_TRACKING_TABLE]
    kept = [table for table in tables if table.name in boundary.kept_tables]
    reset_tables = [table for table in tables if table.name not in boundary.kept_tables]
    deleted = 0
    for table in reversed(reset_tables):
        deleted += conn.execute(_delete_outside(table, meta, boundary)).rowcount or 0
    return ResetSummary(rows_deleted=deleted, table_count=len(reset_tables), tables_kept=len(kept))


class ReflectedStore:
    """The SQLAlchemy reflection adapter implementing ``ISeedStore``.

    ``tenant`` names the tenant (by id) a tenanted store's rows land in and its reads
    are filtered to; unnamed, the store's only tenant. It is resolved once, on the first
    write or read that touches a tenant-owned table, and only against a store that has
    a ``tenants`` table — so a store from before tenancy writes exactly as it always has.

    ``runner`` names the runner id a runner store's runner-scoped rows are stamped with —
    a host directory's ``[[runner]] id``; unnamed, the id in the store's own identity row.
    A name that differs from a registered identity row is refused.
    A store whose runner-scoped ``runner_id`` is required refuses rows it cannot stamp; an
    older one leaves them NULL. Each outbox row's ``seq`` comes from ``outbox_counters``
    once the store carries it. Only a store with a ``runner_identity`` table is a runner store — a hub
    store's ``runner_id`` columns are never stamped.
    """

    def __init__(
        self, engine: Engine, *, tenant: str | None = None, runner: str | None = None, _prepared: bool = False
    ) -> None:
        self._engine = engine
        self._named_tenant = tenant
        self._named_runner = runner
        self._resolved_tenant: str | None = None
        self._scope_rng = random.Random()
        self._prepared = _prepared
        self._metadata: MetaData | None = None

    def prepare(self) -> ReflectedStore:
        """Return an invocation-scoped view which reuses one lazily reflected schema."""
        return ReflectedStore(self._engine, tenant=self._named_tenant, runner=self._named_runner, _prepared=True)

    def dispose(self) -> None:
        """Release the invocation's engine and pooled connections."""
        self._engine.dispose()

    def validate_fixture_rows(self, rows: Sequence[FactRow]) -> None:
        """Preflight the fixture write shape without opening a write transaction."""
        meta = self._reflect()
        if RUNNER_IDENTITY_TABLE in meta.tables:
            raise ValueError("fixture records require a hub store, not a runner store")
        check_drift(_snapshot(meta), rows)

    def validate_runner_rows(self, rows: Sequence[FactRow]) -> None:
        """Preflight a runner store write's shape, stamped as :meth:`write` stamps it, without a write transaction."""
        meta = self._reflect()
        if RUNNER_IDENTITY_TABLE not in meta.tables:
            raise ValueError("a runner mirror requires a runner store")
        schema = _snapshot(meta)
        stamped = stamp_rows(rows, schema, None, self._mint_scope_id, None, self._runner_for(meta))
        require_runner(stamped, schema)
        check_drift(schema, assign_outbox_seqs(stamped, lambda _runner, _lane: 0)[0])

    def _reflect(self) -> MetaData:
        if self._metadata is not None:
            return self._metadata
        meta = MetaData()
        meta.reflect(bind=self._engine)
        if self._prepared:
            self._metadata = meta
        return meta

    def _tenant_for(self, meta: MetaData, tables: Iterable[str]) -> str | None:
        """The tenant to stamp or filter by when touching ``tables``; ``None`` when none
        of them is tenant-owned and no tenant was named."""
        touches_tenant_owned = any(name in meta.tables and TENANT_COLUMN in meta.tables[name].c for name in tables)
        if not touches_tenant_owned and self._named_tenant is None:
            return None
        if self._resolved_tenant is None:
            self._resolved_tenant = self._resolve_tenant(meta)
        return self._resolved_tenant

    def _resolve_tenant(self, meta: MetaData) -> str | None:
        tenants = meta.tables.get(TENANTS_TABLE)
        if tenants is None:
            if self._named_tenant is not None:
                raise TenantResolutionError(
                    f"--tenant {self._named_tenant!r} names a tenant, but this store has no "
                    f"{TENANTS_TABLE!r} table — a runner store, or a hub store from before tenancy"
                )
            return None
        with self._engine.connect() as conn:
            records = [
                TenantRecord(tenant_id=str(row.tenant_id), name=str(row.name))
                for row in conn.execute(select(tenants.c.tenant_id, tenants.c.name).order_by(tenants.c.tenant_id)).all()
            ]
        return resolve_tenant(records, self._named_tenant)

    def _resolve_project(self, meta: MetaData) -> str:
        """The project a row that names none lands in: the store tenant's only project.
        Read on every write that needs it, so a project seeded earlier counts."""
        projects = meta.tables.get(PROJECTS_TABLE)
        if projects is None:
            raise ProjectResolutionError(
                f"the store has project-owned tables but no {PROJECTS_TABLE!r} table — re-migrate the store"
            )
        tenant_id = self._tenant_for(meta, [PROJECTS_TABLE])
        name = projects.c.get("name", projects.c.slug)
        stmt = select(projects.c.project_id, projects.c.slug, name.label("name")).order_by(projects.c.project_id)
        if tenant_id is not None and TENANT_COLUMN in projects.c:
            stmt = stmt.where(projects.c[TENANT_COLUMN] == tenant_id)
        with self._engine.connect() as conn:
            records = [
                ProjectRecord(project_id=str(row.project_id), slug=str(row.slug), name=str(row.name))
                for row in conn.execute(stmt).all()
            ]
        return resolve_project(records)

    def _runner_for(self, meta: MetaData) -> str | None:
        """The runner id a runner store's rows are stamped with; ``None`` in a hub store,
        and in a runner store whose runner never registered and was named none. Raises
        :class:`RunnerResolutionError` when the named runner differs from a registered identity row."""
        if RUNNER_IDENTITY_TABLE not in meta.tables:
            return None
        registered = read_identity_runner_id(self._engine)
        if self._named_runner is None:
            return registered
        if registered is not None and registered != self._named_runner:
            raise RunnerResolutionError(
                f"the named runner {self._named_runner!r} disagrees with this store's identity row, "
                f"{registered!r} — rows stamped with an id the runner never sees"
            )
        return self._named_runner

    def _mint_scope_id(self) -> str:
        return mint(SCOPE_PREFIX, SystemClock(), self._scope_rng)

    def write(self, rows: Sequence[FactRow]) -> None:
        if not rows:
            return
        meta = self._reflect()
        schema = _snapshot(meta)
        tenant_id = self._tenant_for(meta, {row.table for row in rows})
        project_id = self._resolve_project(meta) if needs_project(rows, schema) else None
        runner_id = self._runner_for(meta)
        rows = stamp_rows(rows, schema, tenant_id, self._mint_scope_id, project_id, runner_id)
        require_runner(rows, schema)
        try:
            with self._engine.begin() as conn:
                rows = _allocate_fact_seqs(conn, meta, schema, _allocate_outbox_seqs(conn, meta, rows))
                check_drift(schema, rows)
                driver = conn.connection.driver_connection
                parameter_limit = _BATCH_PARAMETER_LIMIT
                if isinstance(driver, sqlite3.Connection):
                    parameter_limit = min(parameter_limit, driver.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
                by_table: dict[str, list[FactRow]] = {}
                for row in rows:
                    by_table.setdefault(row.table, []).append(row)
                for table in meta.sorted_tables:  # parents before children (FK-safe)
                    _insert_batches(conn, table, by_table.get(table.name, []), parameter_limit)
        except IntegrityError as exc:
            raise SeedIntegrityError(
                "constraint violation writing seeded rows — a referenced row (e.g. a "
                "--chunk/--runner-id this store never seeded) may not exist, or the store "
                f"already carries this data (try `reset` first): {exc.orig}"
            ) from exc

    def reset(self, boundary: ResetBoundary = CLEAR_EVERYTHING) -> ResetSummary:
        meta = self._reflected_for_reset()
        with self._engine.begin() as conn:
            return _reset_to(conn, meta, boundary)

    def reset_hub_env(self, boundary: ResetBoundary) -> ResetSummary:
        """``reset(boundary)``, and in the same transaction delete every ``hub_event_log`` row and set every
        ``work_item_sequence.next_ref`` to 1, so a reset env's first hub item reads ``hub#1`` again."""
        meta = self._reflected_for_reset()
        for table, column in ((HUB_EVENT_LOG_TABLE, None), (WORK_ITEM_SEQUENCE_TABLE, NEXT_REF_COLUMN)):
            if table not in meta.tables or (column is not None and column not in meta.tables[table].c):
                raise SchemaDriftError(f"schema drift: the hub store has no {table!r}{f'.{column}' if column else ''}")
        with self._engine.begin() as conn:
            summary = _reset_to(conn, meta, boundary)
            conn.execute(delete(meta.tables[HUB_EVENT_LOG_TABLE]))
            sequence = meta.tables[WORK_ITEM_SEQUENCE_TABLE]
            conn.execute(update(sequence).values({NEXT_REF_COLUMN: 1}))
        return summary

    def _reflected_for_reset(self) -> MetaData:
        meta = self._reflect()
        if not meta.tables:
            raise SchemaDriftError(
                f"the store has no tables — is it migrated? (run the daemon's `migrate`) — see {GUIDE}"
            )
        return meta

    def query(self, table: str, where: Mapping[str, object] | None = None) -> list[Mapping[str, object]]:
        meta = self._reflect()
        reflected = meta.tables.get(table)
        if reflected is None:
            raise SchemaDriftError(f"schema drift: table {table!r} does not exist in the live store — see {GUIDE}")
        stmt = select(reflected)
        tenant_id = self._tenant_for(meta, [table])
        if tenant_id is not None and TENANT_COLUMN in reflected.c:
            stmt = stmt.where(reflected.c[TENANT_COLUMN] == tenant_id)
        for column, value in (where or {}).items():
            if column not in reflected.c:
                raise SchemaDriftError(f"schema drift: table {table!r} has no column {column!r} — see {GUIDE}")
            stmt = stmt.where(reflected.c[column] == value)
        with self._engine.connect() as conn:
            return [dict(row) for row in conn.execute(stmt).mappings().all()]

    def query_tables(self, columns: Mapping[str, set[str]]) -> dict[str, list[Mapping[str, object]]]:
        """Read each requested table once after checking its required columns."""
        if not columns:
            return {}
        if "membership_facts" in columns:
            raise ValueError("membership_facts requires query_latest_memberships")
        meta = self._reflect()
        tenant_id = self._tenant_for(meta, columns)
        statements: dict[str, Select[Any]] = {}
        for name, required in columns.items():
            table = meta.tables.get(name)
            if table is None:
                raise SchemaDriftError(f"schema drift: table {name!r} does not exist in the live store — see {GUIDE}")
            missing = required - set(table.c.keys())
            if missing:
                raise SchemaDriftError(f"schema drift: table {name!r} has no column(s) {sorted(missing)} — see {GUIDE}")
            stmt = select(table)
            if tenant_id is not None and TENANT_COLUMN in table.c:
                stmt = stmt.where(table.c[TENANT_COLUMN] == tenant_id)
            statements[name] = stmt
        with self._engine.connect() as conn:
            return {name: [dict(row) for row in conn.execute(stmt).mappings()] for name, stmt in statements.items()}

    def query_keyed(
        self, table: str, column: str, keys: Collection[str], required: set[str]
    ) -> list[Mapping[str, object]]:
        """Read ``column`` and ``required`` of the tenant's rows of ``table`` whose ``column`` is among ``keys``, one
        query per parameter batch."""
        meta = self._reflect()
        reflected = meta.tables.get(table)
        if reflected is None:
            raise SchemaDriftError(f"schema drift: table {table!r} does not exist in the live store — see {GUIDE}")
        missing = {column, *required} - set(reflected.c.keys())
        if missing:
            raise SchemaDriftError(f"schema drift: table {table!r} has no column(s) {sorted(missing)} — see {GUIDE}")
        tenant_id = self._tenant_for(meta, [table])
        unique = sorted(set(keys))
        size = _BATCH_PARAMETER_LIMIT - 1
        rows: list[Mapping[str, object]] = []
        with self._engine.connect() as conn:
            for start in range(0, len(unique), size):
                chosen = [reflected.c[name] for name in sorted({column, *required})]
                stmt = select(*chosen).where(reflected.c[column].in_(unique[start : start + size]))
                if tenant_id is not None and TENANT_COLUMN in reflected.c:
                    stmt = stmt.where(reflected.c[TENANT_COLUMN] == tenant_id)
                rows.extend(dict(row) for row in conn.execute(stmt).mappings())
        return rows

    def query_latest_memberships(self) -> list[Mapping[str, object]]:
        """Read only the latest membership fact per user in one tenant."""
        return self.query_latest_facts("membership_facts", "user_id", set())

    def query_latest_facts(self, name: str, key: str, required: set[str]) -> list[Mapping[str, object]]:
        """Read only the newest fact (greatest ``id``) per ``key`` in one tenant, after checking ``required``."""
        meta = self._reflect()
        table = meta.tables.get(name)
        if table is None:
            raise SchemaDriftError(f"schema drift: table {name!r} does not exist in the live store — see {GUIDE}")
        missing = {"id", "tenant_id", key, *required} - set(table.c.keys())
        if missing:
            raise SchemaDriftError(f"schema drift: table {name!r} has no column(s) {sorted(missing)} — see {GUIDE}")
        tenant_id = self._tenant_for(meta, [name])
        if tenant_id is None:
            raise TenantResolutionError(f"{name} requires a tenant-scoped store")
        latest = (
            select(func.max(table.c.id).label("id"))
            .where(table.c.tenant_id == tenant_id)
            .group_by(table.c[key])
            .subquery()
        )
        stmt = select(table).join(latest, table.c.id == latest.c.id).where(table.c.tenant_id == tenant_id)
        with self._engine.connect() as conn:
            return [dict(row) for row in conn.execute(stmt).mappings()]

    def has_column(self, table: str, column: str) -> bool:
        reflected = _snapshot(self._reflect()).get(table)
        return reflected is not None and column in reflected.columns


# Typecheck-time Protocol/adapter conformance sentinel (bzh:dependency-inversion) — pyright
# rejects the return if ReflectedStore drifts from ISeedStore.
def _conforms_seed_store(x: ReflectedStore) -> ISeedStore:  # pyright: ignore[reportUnusedFunction]
    return x
