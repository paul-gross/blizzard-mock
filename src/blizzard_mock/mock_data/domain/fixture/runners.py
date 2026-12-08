"""Runners-kind reference, refusal, and reconciliation rules over a read-only target snapshot."""

import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

from pydantic import BaseModel

from .application import ApplicationPlan, ApplicationRefusal, DeclarationView, Difference, Document, Intention
from .models import Brake, Host, Person, Runner, RunnersFixture, UsageMiss, UsageSample
from .persistence import LedgerEntry
from .time import is_relative, parse_duration, resolve_fixture_instant

#: The ``last_seen`` an offline host or runner takes when it declares none.
DEFAULT_OFFLINE_LAST_SEEN = "-8h"
#: Fields only a host-less runner sets.
HOSTLESS_FIELDS = ("subscriptions", "projects", "usage_samples", "usage_misses")
#: Fields only a hosted runner sets.
HOSTED_FIELDS = ("subscription", "bindings", "agents")
BRAKES = ("fleet_paused", "local_paused", "retired")
_TIME_KEYS = frozenset({"at", "resets_at", "until", "last_seen"})

Row = Mapping[str, object]


@dataclass(frozen=True)
class RunnersSnapshot:
    """What the env holds for the runners kind: hub-ledger rows by ``(kind, key)``, the tenant's store rows with only
    each key's newest pause, lifecycle, and host-lifecycle fact, project ids by slug, and usernames by person key."""

    instant: datetime
    cutoff: timedelta
    ledger: Mapping[tuple[str, str], LedgerEntry] = field(default_factory=dict[tuple[str, str], LedgerEntry])
    hosts: Sequence[Row] = ()
    runners: Sequence[Row] = ()
    fleet_pauses: Sequence[Row] = ()
    local_pauses: Sequence[Row] = ()
    lifecycles: Sequence[Row] = ()
    host_lifecycles: Sequence[Row] = ()
    runner_samples: Sequence[Row] = ()
    runner_misses: Sequence[Row] = ()
    host_samples: Sequence[Row] = ()
    host_misses: Sequence[Row] = ()
    projects: Mapping[str, str] = field(default_factory=dict[str, str])
    people: Mapping[str, str] = field(default_factory=dict[str, str])


class RunnersReader(Protocol):
    def snapshot(self) -> RunnersSnapshot: ...


def stored_instant(value: object) -> datetime | None:
    """A store timestamp as an aware UTC instant; a naive one is UTC, as the hub stores it."""
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def presence_of(registered_at: object, last_seen_at: object, instant: datetime, cutoff: timedelta) -> str:
    """The presence the hub reads a held host or runner in at ``instant``."""
    seen = stored_instant(last_seen_at)
    if stored_instant(registered_at) is None or seen is None:
        return "never-connected"
    return "online" if instant - seen <= cutoff else "offline"


def window_entries(sample: UsageSample, time: Callable[[str], str]) -> list[dict[str, object]]:
    """A sample's windows as both the store row and the comparison encode them, each time through ``time``."""
    return [
        {
            "window": window.window,
            "utilization_pct": window.utilization_pct,
            "resets_at": time(window.resets_at),
            "window_seconds": window_seconds(window.window, window.window_seconds),
        }
        for window in sample.windows
    ]


def declining_entries(runner: Runner, time: Callable[[str], str]) -> list[dict[str, object]]:
    """A runner's declining levers as both the store row and the comparison encode them."""
    return [
        {
            "lever": item.lever,
            "detail": item.detail,
            "subscription": item.subscription,
            "until": None if item.until is None else time(item.until),
        }
        for item in runner.declining
    ]


def _documents(documents: Sequence[Document]) -> Iterator[tuple[Document, RunnersFixture]]:
    for document in documents:
        yield document, cast(RunnersFixture, document.fixture)


def _times(record: Host | Runner) -> Iterator[tuple[tuple[str | int, ...], str]]:
    if record.last_seen is not None:
        yield ("last_seen",), record.last_seen
    for index, sample in enumerate(record.usage_samples):
        yield ("usage_samples", index, "at"), sample.at
        for position, window in enumerate(sample.windows):
            yield ("usage_samples", index, "windows", position, "resets_at"), window.resets_at
    for index, miss in enumerate(record.usage_misses):
        yield ("usage_misses", index, "at"), miss.at
    if isinstance(record, Runner):
        for index, declining in enumerate(record.declining):
            if declining.until is not None:
                yield ("declining", index, "until"), declining.until
        for name in BRAKES:
            brake = cast(Brake | None, getattr(record, name))
            if brake is not None:
                yield (name, "at"), brake.at


def _usage_checks(
    document: Document,
    path: tuple[str | int, ...],
    roster: frozenset[str] | None,
    samples: Sequence[UsageSample],
    misses: Sequence[UsageMiss],
) -> None:
    for field_name, items in (("usage_samples", samples), ("usage_misses", misses)):
        seen: set[str] = set()
        for index, item in enumerate(items):
            where = document.location((*path, field_name, index, "subscription"))
            if roster is None or item.subscription not in roster:
                raise ApplicationRefusal(f"{where}: subscription {item.subscription} is not in its holder's roster")
            if item.subscription in seen:
                noun = "sample" if field_name == "usage_samples" else "miss"
                raise ApplicationRefusal(f"{where}: a second usage {noun} for {item.subscription}")
            seen.add(item.subscription)


def _roster(subscriptions: object) -> list[dict[str, object]] | None:
    return None if subscriptions is None else cast(list[dict[str, object]], json.loads(str(subscriptions)))


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _fixture_time(value: str, anchor: datetime) -> str:
    return value if is_relative(value) else _iso(resolve_fixture_instant(value, anchor))


def _held_time(value: object) -> str | None:
    instant = stored_instant(value)
    return None if instant is None else _iso(instant)


def _masked(held: object, declared: object, key: str = "") -> object:
    """``held`` with each time the fixture declares relatively replaced by that expression, so it is not compared."""
    if key in _TIME_KEYS and isinstance(declared, str) and is_relative(declared):
        return declared
    if isinstance(held, dict) and isinstance(declared, dict):
        held_map = cast(dict[str, object], held)
        declared_map = cast(dict[str, object], declared)
        return {name: _masked(value, declared_map.get(name), name) for name, value in held_map.items()}
    if isinstance(held, list) and isinstance(declared, list):
        held_list = cast(list[object], held)
        declared_list = cast(list[object], declared)
        return [
            _masked(value, declared_list[index] if index < len(declared_list) else None, key)
            for index, value in enumerate(held_list)
        ]
    return cast(object, held)


def _sample_view(sample: UsageSample, anchor: datetime) -> dict[str, object]:
    return {
        "subscription": sample.subscription,
        "at": _fixture_time(sample.at, anchor),
        "fingerprint": sample.fingerprint,
        "windows": window_entries(sample, lambda value: _fixture_time(value, anchor)),
    }


def window_seconds(window: str, declared: int | None) -> int:
    """A window's length: as declared, else read off a duration label (``5h`` is 18000)."""
    return declared if declared is not None else int(parse_duration(window).total_seconds())


def _held_samples(rows: Sequence[Row]) -> list[dict[str, object]]:
    views: list[dict[str, object]] = []
    for row in sorted(rows, key=lambda item: str(item["slug"])):
        windows = cast(list[dict[str, object]], json.loads(str(row["windows"])))
        views.append(
            {
                "subscription": row["slug"],
                "at": _held_time(row["sampled_at"]),
                "fingerprint": row.get("fingerprint"),
                "windows": [
                    {
                        "window": window.get("window"),
                        "utilization_pct": window.get("utilization_pct"),
                        "resets_at": _held_time(window.get("resets_at")),
                        "window_seconds": window.get("window_seconds"),
                    }
                    for window in windows
                ],
            }
        )
    return views


def _held_misses(rows: Sequence[Row]) -> list[dict[str, object]]:
    return [
        {"subscription": row["slug"], "at": _held_time(row["missed_at"]), "reason": row["reason"]}
        for row in sorted(rows, key=lambda item: str(item["slug"]))
    ]


def _brake_view(brake: Brake | None, anchor: datetime, username: str | None) -> dict[str, object] | None:
    if brake is None:
        return None
    view: dict[str, object] = {"at": _fixture_time(brake.at, anchor)}
    if "by" in brake.model_fields_set:
        view["by"] = username or "operator"
    if "reason" in brake.model_fields_set:
        view["reason"] = brake.reason
    return view


def _held_brake(row: Row | None, flag: str) -> dict[str, object] | None:
    if row is None or not row[flag]:
        return None
    return {"at": _held_time(row["set_at"]), "by": row["set_by"], "reason": row.get("reason")}


def _json_list(value: object) -> list[object]:
    return cast(list[object], json.loads(str(value))) if value else []


def _compare(
    kind: str, key: str, declared: Mapping[str, object], held: Mapping[str, object], brakes: Sequence[str] = ()
) -> list[Difference]:
    differences: list[Difference] = []
    for name, value in declared.items():
        actual = _masked(held.get(name), value, name)
        if name in brakes and value is not None and actual is not None:
            for part, part_value in cast(dict[str, object], value).items():
                part_actual = _masked(cast(dict[str, object], actual).get(part), part_value, part)
                if part_actual != part_value:
                    differences.append(Difference(kind, key, f"{name}.{part}", part_actual, part_value))
        elif actual != value:
            differences.append(Difference(kind, key, name, actual, value))
    return differences


def _declared_value(record: Host | Runner, name: str, anchor: datetime, usernames: Mapping[str, str]) -> object:
    if name == "last_seen":
        return None if record.last_seen is None else _fixture_time(record.last_seen, anchor)
    if name == "usage_samples":
        return [_sample_view(item, anchor) for item in sorted(record.usage_samples, key=lambda s: s.subscription)]
    if name == "usage_misses":
        return [
            {"subscription": item.subscription, "at": _fixture_time(item.at, anchor), "reason": item.reason}
            for item in sorted(record.usage_misses, key=lambda m: m.subscription)
        ]
    value = getattr(record, name)
    if name in BRAKES:
        return _brake_view(cast(Brake | None, value), anchor, usernames.get(name))
    if name == "declining":
        return declining_entries(cast(Runner, record), lambda item: _fixture_time(item, anchor))
    if name == "bindings":
        return [{"project": item.project, "workspace": item.workspace} for item in cast(Runner, record).bindings]
    if name in ("workspaces", "capabilities") or (name == "subscriptions" and value is not None):
        return [item.model_dump(mode="json") for item in cast(list[BaseModel], value)]
    return cast(object, value)


def _declared_view(record: Host | Runner, anchor: datetime, usernames: Mapping[str, str]) -> dict[str, object]:
    """Every field the record declares, encoded as compared; a relative ``last_seen`` is presence's alone."""
    declared: dict[str, object] = {}
    for name in record.model_fields_set - {"key"}:
        if name == "last_seen" and record.last_seen is not None and is_relative(record.last_seen):
            continue
        declared[name] = _declared_value(record, name, anchor, usernames)
    return declared


@dataclass(frozen=True)
class _Index:
    """The snapshot keyed for planning: held rows by minted id, usage rows by table and owner, and facts by runner."""

    snapshot: RunnersSnapshot
    hosts: Mapping[str, Row]
    runners: Mapping[str, Row]
    usage: Mapping[tuple[str, str], Sequence[Row]]
    facts: Mapping[tuple[str, str], Row]

    @classmethod
    def of(cls, snapshot: RunnersSnapshot) -> "_Index":
        usage: dict[tuple[str, str], list[Row]] = {}
        for table, owner, rows in (
            ("samples", "host_id", snapshot.host_samples),
            ("misses", "host_id", snapshot.host_misses),
            ("samples", "runner_id", snapshot.runner_samples),
            ("misses", "runner_id", snapshot.runner_misses),
        ):
            for row in rows:
                usage.setdefault((table, str(row[owner])), []).append(row)
        facts = {
            (name, str(row["runner_id"])): row
            for name, rows in zip(
                BRAKES, (snapshot.fleet_pauses, snapshot.local_pauses, snapshot.lifecycles), strict=True
            )
            for row in rows
        }
        return cls(
            snapshot,
            {str(row["host_id"]): row for row in snapshot.hosts},
            {str(row["runner_id"]): row for row in snapshot.runners},
            usage,
            facts,
        )

    def held(self, kind: str, key: str) -> Row | None:
        entry = self.snapshot.ledger.get((kind, key))
        if entry is None or entry.minted_id is None:
            return None
        return (self.hosts if kind == "host" else self.runners).get(entry.minted_id)

    def held_view(self, row: Row, identity: str) -> dict[str, object]:
        """The fields a host and a runner both hold, read as the fixture declares them."""
        snapshot = self.snapshot
        return {
            "name": row["name"],
            "presence": presence_of(row["registered_at"], row["last_seen_at"], snapshot.instant, snapshot.cutoff),
            "last_seen": _held_time(row["last_seen_at"]),
            "usage_samples": _held_samples(self.usage.get(("samples", identity), ())),
            "usage_misses": _held_misses(self.usage.get(("misses", identity), ())),
        }

    def host_view(self, row: Row) -> dict[str, object]:
        return {
            **self.held_view(row, str(row["host_id"])),
            "workspaces": [
                {"claim_limit": 1, **item} for item in cast(list[dict[str, object]], _json_list(row["workspaces"]))
            ],
            "subscriptions": _json_list(row["subscriptions"]),
        }

    def runner_view(self, row: Row) -> dict[str, object]:
        identity = str(row["runner_id"])
        host_keys = {
            entry.minted_id: key
            for (kind, key), entry in self.snapshot.ledger.items()
            if kind == "host" and entry.minted_id
        }
        capabilities = cast(list[dict[str, object]], _json_list(row["capabilities"]))
        declining = cast(list[dict[str, object]], _json_list(row["declining"]))
        bindings = cast(list[dict[str, object]], _json_list(row["bindings"]))
        served = cast(list[dict[str, object]], _json_list(row["projects"]))
        return {
            **self.held_view(row, identity),
            "capabilities": [
                {
                    "harness_id": item.get("harness_id"),
                    "version": item.get("version"),
                    "default": item.get("default", False),
                    "available": item.get("available", True),
                    "supported_models": item.get("supported_models") or [],
                }
                for item in capabilities
            ],
            "gates": _json_list(row["gates"]),
            "version": row["reported_version"],
            "version_refused": row["version_refusal"],
            "declining": [
                {
                    "lever": item.get("lever"),
                    "detail": item.get("detail"),
                    "subscription": item.get("subscription"),
                    "until": _held_time(item.get("until")),
                }
                for item in declining
            ],
            "fleet_paused": _held_brake(self.facts.get(("fleet_paused", identity)), "paused"),
            "local_paused": _held_brake(self.facts.get(("local_paused", identity)), "paused"),
            "retired": _held_brake(self.facts.get(("retired", identity)), "retired"),
            "host": None if row["host_id"] is None else host_keys.get(str(row["host_id"]), row["host_id"]),
            "subscription": row["subscription"],
            "bindings": [{"project": item.get("project"), "workspace": item.get("workspace_id")} for item in bindings],
            "agents": row["agents"],
            "subscriptions": _roster(row["subscriptions"]),
            "projects": [item.get("entry") for item in served],
            "usage_samples": _held_samples(self.usage.get(("samples", identity), ())),
            "usage_misses": _held_misses(self.usage.get(("misses", identity), ())),
        }

    def host_roster(self, key: str, declared: Mapping[str, Host]) -> tuple[frozenset[str], frozenset[str]] | None:
        """A host's subscription slugs and workspace ids, as this apply declares it or else as the env holds it."""
        host = declared.get(key)
        if host is not None:
            return (
                frozenset(item.slug for item in host.subscriptions),
                frozenset(item.workspace_id for item in host.workspaces),
            )
        row = self.held("host", key)
        if row is None:
            return None
        subscriptions = cast(list[dict[str, object]], _json_list(row["subscriptions"]))
        workspaces = cast(list[dict[str, object]], _json_list(row["workspaces"]))
        return (
            frozenset(str(item["slug"]) for item in subscriptions),
            frozenset(str(item["workspace_id"]) for item in workspaces),
        )


def _validate_record(document: Document, field_name: str, index: int, record: Host | Runner) -> None:
    if isinstance(record, Runner) and record.key == "self":
        raise ApplicationRefusal(
            f"{document.location((field_name, index))}: runner key self is reserved for the env's own runner"
        )
    for path, value in _times(record):
        if not is_relative(value):
            try:
                resolve_fixture_instant(value, datetime(1970, 1, 1, tzinfo=UTC))
            except ValueError as exc:
                raise ApplicationRefusal(f"{document.location((field_name, index, *path))}: {exc}") from None


def _validate_runner(document: Document, index: int, runner: Runner) -> None:
    path = ("runners", index)
    forbidden, role = (HOSTLESS_FIELDS, "hosted") if runner.host is not None else (HOSTED_FIELDS, "host-less")
    for name in forbidden:
        if name in runner.model_fields_set:
            raise ApplicationRefusal(f"{document.location((*path, name))}: a {role} runner cannot set {name}")
    for name, noun in (("fleet_paused", "a fleet pause"), ("retired", "a retirement")):
        brake = cast(Brake | None, getattr(runner, name))
        if brake is not None and brake.reason is not None:
            raise ApplicationRefusal(f"{document.location((*path, name, 'reason'))}: {noun} carries no reason")
    for position, slug in enumerate(runner.projects):
        if slug in runner.projects[:position]:
            raise ApplicationRefusal(
                f"{document.location((*path, 'projects', position))}: a second projects entry for {slug}"
            )
    roster = None if runner.subscriptions is None else frozenset(s.slug for s in runner.subscriptions)
    _usage_checks(document, path, roster, runner.usage_samples, runner.usage_misses)


def _check_offline(
    document: Document, path: tuple[str | int, ...], record: Host | Runner, snapshot: RunnersSnapshot
) -> None:
    if record.presence != "offline":
        return
    seen = resolve_fixture_instant(record.last_seen or DEFAULT_OFFLINE_LAST_SEEN, snapshot.instant)
    if snapshot.instant - seen <= snapshot.cutoff:
        where = document.location((*path, "last_seen" if record.last_seen is not None else "presence"))
        raise ApplicationRefusal(
            f"{where}: offline {record.key} last_seen must be older than the env's offline cutoff "
            f"({int(snapshot.cutoff.total_seconds())}s)"
        )


def _check_host_names(fixtures: Sequence[tuple[Document, RunnersFixture]], index: _Index) -> None:
    """Refuse a host whose name another live host holds: declared earlier in this apply, or held by the env."""
    retired = {str(row["host_id"]) for row in index.snapshot.host_lifecycles if row["retired"]}
    live = {str(row["name"]): identity for identity, row in index.hosts.items() if identity not in retired}
    declared: set[str] = set()
    for document, fixture in fixtures:
        for position, host in enumerate(fixture.hosts):
            where = document.location(("hosts", position, "name"))
            if host.name in declared:
                raise ApplicationRefusal(f"{where}: a second live host named {host.name}")
            declared.add(host.name)
            entry = index.snapshot.ledger.get(("host", host.key))
            holder = live.get(host.name)
            if holder is not None and (entry is None or entry.minted_id != holder):
                raise ApplicationRefusal(f"{where}: host name {host.name} is held by another live host")


def _resolve_runner(
    document: Document,
    position: int,
    runner: Runner,
    index: _Index,
    declarations: DeclarationView,
    declared_hosts: Mapping[str, Host],
) -> dict[str, str]:
    """Refuse the runner's unresolved references, returning the username each brake's ``by`` resolves to."""
    path = ("runners", position)
    snapshot = index.snapshot
    _check_offline(document, path, runner, snapshot)
    if runner.host is not None:
        roster = index.host_roster(runner.host, declared_hosts)
        if roster is None:
            raise ApplicationRefusal(f"{document.location((*path, 'host'))}: unresolved host reference {runner.host}")
        subscriptions, workspaces = roster
        if runner.subscription is not None and runner.subscription not in subscriptions:
            raise ApplicationRefusal(
                f"{document.location((*path, 'subscription'))}: subscription {runner.subscription} "
                f"is not in host {runner.host}'s roster"
            )
        for slot, binding in enumerate(runner.bindings):
            if binding.workspace not in workspaces:
                raise ApplicationRefusal(
                    f"{document.location((*path, 'bindings', slot, 'workspace'))}: workspace "
                    f"{binding.workspace} is not one host {runner.host} declares"
                )
    references = [((*path, "projects", slot), slug) for slot, slug in enumerate(runner.projects)]
    references += [((*path, "bindings", slot, "project"), item.project) for slot, item in enumerate(runner.bindings)]
    for where, slug in references:
        if ("project", None, slug) not in declarations.records and slug not in snapshot.projects:
            raise ApplicationRefusal(f"{document.location(where)}: unresolved project reference {slug}")
    resolved: dict[str, str] = {}
    for name in BRAKES:
        brake = cast(Brake | None, getattr(runner, name))
        if brake is None or brake.by is None:
            continue
        declared = declarations.records.get(("person", None, brake.by))
        username = declared.username if isinstance(declared, Person) else snapshot.people.get(brake.by)
        if username is None:
            raise ApplicationRefusal(
                f"{document.location((*path, name, 'by'))}: unresolved person reference {brake.by}"
            )
        resolved[name] = username
    return resolved


class RunnersHandler:
    """Plans a runners fixture's hosts and runners: step-3 refusals, then create, unchanged, or unreconciled."""

    def __init__(self, reader: RunnersReader) -> None:
        self._reader = reader

    def validate(self, documents: Sequence[Document]) -> None:
        seen: set[tuple[str, str]] = set()
        for document, fixture in _documents(documents):
            for field_name, kind, records in (
                ("hosts", "host", cast(Sequence[Host | Runner], fixture.hosts)),
                ("runners", "runner", cast(Sequence[Host | Runner], fixture.runners)),
            ):
                for index, record in enumerate(records):
                    _validate_record(document, field_name, index, record)
                    if (kind, record.key) in seen:
                        raise ApplicationRefusal(
                            f"{document.location((field_name, index))}: duplicate {kind} key {record.key}"
                        )
                    seen.add((kind, record.key))
            for index, host in enumerate(fixture.hosts):
                roster = frozenset(item.slug for item in host.subscriptions)
                _usage_checks(document, ("hosts", index), roster, host.usage_samples, host.usage_misses)
            for index, runner in enumerate(fixture.runners):
                _validate_runner(document, index, runner)

    def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
        del prefix  # Prefixing has already rewritten every key and reference.
        fixtures = list(_documents(documents))
        if not any(fixture.hosts or fixture.runners for _, fixture in fixtures):
            return ApplicationPlan((), ())
        index = _Index.of(self._reader.snapshot())
        declared_hosts = {host.key: host for _, fixture in fixtures for host in fixture.hosts}
        _check_host_names(fixtures, index)
        usernames: dict[str, dict[str, str]] = {}
        for document, fixture in fixtures:
            for position, host in enumerate(fixture.hosts):
                _check_offline(document, ("hosts", position), host, index.snapshot)
            for position, runner in enumerate(fixture.runners):
                usernames[runner.key] = _resolve_runner(document, position, runner, index, declarations, declared_hosts)
        intentions: list[Intention] = []
        differences: list[Difference] = []
        for host in declared_hosts.values():
            intention, found = _plan_host(host, index)
            intentions.append(intention)
            differences.extend(found)
        created_hosts = {item.key for item in intentions if item.action == "create"}
        for runner in (runner for _, fixture in fixtures for runner in fixture.runners):
            intention, found = _plan_runner(runner, index, usernames[runner.key], created_hosts)
            intentions.append(intention)
            differences.extend(found)
        return ApplicationPlan(tuple(intentions), tuple(differences))


def _plan_host(host: Host, index: _Index) -> tuple[Intention, list[Difference]]:
    row = index.held("host", host.key)
    entry = index.snapshot.ledger.get(("host", host.key))
    if row is None:
        return _create("host", host.key, host, entry, {}), []
    found = _compare("host", host.key, _declared_view(host, index.snapshot.instant, {}), index.host_view(row))
    return _held_intention("host", host.key, str(row["host_id"]), entry, found, host), found


def _plan_runner(
    runner: Runner, index: _Index, usernames: Mapping[str, str], created_hosts: set[str]
) -> tuple[Intention, list[Difference]]:
    row = index.held("runner", runner.key)
    entry = index.snapshot.ledger.get(("runner", runner.key))
    if row is None:
        context: dict[str, object] = {"usernames": usernames}
        host_row = None if runner.host is None else index.held("host", runner.host)
        if host_row is not None and runner.host not in created_hosts:
            context["host_id"] = str(host_row["host_id"])
        return _create("runner", runner.key, runner, entry, context), []
    declared = _declared_view(runner, index.snapshot.instant, usernames)
    found = _compare("runner", runner.key, declared, index.runner_view(row), BRAKES)
    return _held_intention("runner", runner.key, str(row["runner_id"]), entry, found, runner), found


def _create(
    kind: str, key: str, record: Host | Runner, entry: LedgerEntry | None, context: Mapping[str, object]
) -> Intention:
    reserved = entry.minted_id if entry is not None and entry.state == "pending" else None
    return Intention(kind, key, "create", context={**context, "record": record, "id": reserved})


def _held_intention(
    kind: str,
    key: str,
    identity: str,
    entry: LedgerEntry | None,
    differences: Sequence[Difference],
    record: Host | Runner,
) -> Intention:
    held = "unchanged" if entry is not None and entry.state == "done" else "adopt"
    action = "unreconciled" if differences else held
    return Intention(kind, key, action, context={"record": record, "id": identity})
