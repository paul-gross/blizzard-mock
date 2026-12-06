"""Read what the env holds for the runners kind: its store tables, ledger rows, project ids, and offline cutoff."""

from collections.abc import Callable, Mapping
from datetime import datetime, timedelta

from ..domain.fixture.persistence import LedgerEntry, ReadFixtureStore
from ..domain.fixture.runner_records import drift_shapes
from ..domain.fixture.runners import RunnersSnapshot

_USAGE = {"slug", "name", "updated_at", "tenant_id"}
_COLUMNS: dict[str, set[str]] = {
    "hosts": {"host_id", "name", "registered_at", "last_seen_at", "workspaces", "subscriptions", "token_hash"},
    "runner_registrations": {
        "runner_id",
        "name",
        "registered_at",
        "last_seen_at",
        "capabilities",
        "subscriptions",
        "gates",
        "projects",
        "host_id",
        "bindings",
        "subscription",
        "agents",
        "declining",
        "reported_version",
        "version_refusal",
    },
    "runner_external_usage": {"runner_id", "sampled_at", "windows", "fingerprint", *_USAGE},
    "runner_external_usage_misses": {"runner_id", "missed_at", "reason", *_USAGE},
    "host_external_usage": {"host_id", "sampled_at", "windows", "fingerprint", *_USAGE},
    "host_external_usage_misses": {"host_id", "missed_at", "reason", *_USAGE},
    "users": {"id", "username"},
}
#: Fact tables read newest-per-key: each table's key column and the columns the plan reads.
_FACTS: dict[str, tuple[str, set[str]]] = {
    "runner_pause_facts": ("runner_id", {"paused", "set_at", "set_by"}),
    "runner_local_pause_facts": ("runner_id", {"paused", "set_at", "set_by", "reason"}),
    "runner_lifecycle_facts": ("runner_id", {"retired", "set_at", "set_by"}),
    "host_lifecycle_facts": ("host_id", {"retired"}),
}


class StoreRunnersReader:
    """A :class:`~..domain.fixture.runners.RunnersReader` over the apply's shared hub reads: one query per table,
    each fact table read newest-per-key."""

    def __init__(
        self,
        *,
        instant: datetime,
        tenant: Callable[[], str | None],
        ledger: Callable[[], Mapping[tuple[str, str, str, str], LedgerEntry]],
        store: Callable[[], ReadFixtureStore],
        projects: Callable[[], Mapping[str, str]],
        cutoff: Callable[[], int],
    ) -> None:
        self._instant = instant
        self._tenant = tenant
        self._ledger = ledger
        self._store = store
        self._projects = projects
        self._cutoff = cutoff

    def snapshot(self) -> RunnersSnapshot:
        cutoff = timedelta(seconds=self._cutoff())
        tenant = self._tenant()
        if tenant is None:
            return RunnersSnapshot(instant=self._instant, cutoff=cutoff)
        projects = self._projects()
        ledger = {
            (entry.kind, entry.key): entry
            for entry in self._ledger().values()
            if entry.tenant_id == tenant and entry.store == "hub" and entry.kind in {"host", "runner", "person"}
        }
        store = self._store()
        store.validate_fixture_rows(drift_shapes(self._instant, tenant))
        rows = store.query_tables(_COLUMNS)
        facts = {name: store.query_latest_facts(name, key, required) for name, (key, required) in _FACTS.items()}
        usernames = {str(row["id"]): str(row["username"]) for row in rows["users"]}
        people = {
            key: usernames[entry.minted_id]
            for (kind, key), entry in ledger.items()
            if kind == "person" and entry.minted_id in usernames
        }
        return RunnersSnapshot(
            instant=self._instant,
            cutoff=cutoff,
            ledger=ledger,
            hosts=rows["hosts"],
            runners=rows["runner_registrations"],
            fleet_pauses=facts["runner_pause_facts"],
            local_pauses=facts["runner_local_pause_facts"],
            lifecycles=facts["runner_lifecycle_facts"],
            host_lifecycles=facts["host_lifecycle_facts"],
            runner_samples=rows["runner_external_usage"],
            runner_misses=rows["runner_external_usage_misses"],
            host_samples=rows["host_external_usage"],
            host_misses=rows["host_external_usage_misses"],
            projects=projects,
            people=people,
        )
