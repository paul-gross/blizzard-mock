"""Runners-kind reference, refusal, and reconciliation rules over a read-only target snapshot."""

import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Protocol, cast

from .application import ApplicationPlan, ApplicationRefusal, DeclarationView, Difference, Document, Intention
from .models import Brake, Host, Person, Runner, RunnersFixture, UsageMiss, UsageSample
from .persistence import LedgerEntry
from .time import parse_duration, resolve_invitation_time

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
    """What the env holds for the runners kind, read once per apply.

    ``ledger`` holds the hub ledger's host, runner, and person rows by ``(kind, key)``; the row lists are the tenant's
    store rows, one read per table; ``projects`` maps the tenant's project slugs to ids and ``people`` a person key the
    ledger records to its username.
    """

    instant: datetime
    cutoff: timedelta
    ledger: Mapping[tuple[str, str], LedgerEntry] = field(default_factory=dict[tuple[str, str], LedgerEntry])
    hosts: Sequence[Row] = ()
    runners: Sequence[Row] = ()
    fleet_pauses: Sequence[Row] = ()
    local_pauses: Sequence[Row] = ()
    lifecycles: Sequence[Row] = ()
    runner_samples: Sequence[Row] = ()
    runner_misses: Sequence[Row] = ()
    host_samples: Sequence[Row] = ()
    host_misses: Sequence[Row] = ()
    projects: Mapping[str, str] = field(default_factory=dict[str, str])
    people: Mapping[str, str] = field(default_factory=dict[str, str])


class RunnersReader(Protocol):
    def snapshot(self) -> RunnersSnapshot: ...


def is_relative(value: str) -> bool:
    return value == "now" or value.startswith(("+", "-"))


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


def newest(rows: Sequence[Row], owner: str) -> dict[str, Row]:
    """Each owner's newest fact, picked from one read by the greatest ``id``."""
    picked: dict[str, Row] = {}
    for row in rows:
        key = str(row[owner])
        held = picked.get(key)
        if held is None or cast(int, row["id"]) > cast(int, held["id"]):
            picked[key] = row
    return picked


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
    return value if is_relative(value) else _iso(resolve_invitation_time(value, anchor))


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
        "windows": [
            {
                "window": window.window,
                "utilization_pct": window.utilization_pct,
                "resets_at": _fixture_time(window.resets_at, anchor),
                "window_seconds": window_seconds(window.window, window.window_seconds),
            }
            for window in sample.windows
        ],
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


@dataclass(frozen=True)
class _Held:
    """A held host's or runner's store state, gathered from the snapshot's per-table reads."""

    row: Row
    samples: Sequence[Row] = ()
    misses: Sequence[Row] = ()
    brakes: Mapping[str, Row | None] = field(default_factory=dict[str, Row | None])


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


def _host_views(
    host: Host, held: _Held, anchor: datetime, snapshot: RunnersSnapshot
) -> tuple[dict[str, object], dict[str, object]]:
    declared: dict[str, object] = {}
    for name in host.model_fields_set - {"key"}:
        if name == "last_seen" and host.last_seen is not None and is_relative(host.last_seen):
            continue
        declared[name] = _host_value(host, name, anchor)
    row = held.row
    env: dict[str, object] = {
        "name": row["name"],
        "presence": presence_of(row["registered_at"], row["last_seen_at"], snapshot.instant, snapshot.cutoff),
        "last_seen": _held_time(row["last_seen_at"]),
        "workspaces": _json_list(row["workspaces"]),
        "subscriptions": _json_list(row["subscriptions"]),
        "usage_samples": _held_samples(held.samples),
        "usage_misses": _held_misses(held.misses),
    }
    return declared, env


def _host_value(host: Host, name: str, anchor: datetime) -> object:
    if name == "last_seen":
        return None if host.last_seen is None else _fixture_time(host.last_seen, anchor)
    if name == "workspaces":
        return [item.model_dump(mode="json") for item in host.workspaces]
    if name == "subscriptions":
        return [item.model_dump(mode="json") for item in host.subscriptions]
    if name == "usage_samples":
        return [_sample_view(item, anchor) for item in sorted(host.usage_samples, key=lambda s: s.subscription)]
    if name == "usage_misses":
        return [
            {"subscription": item.subscription, "at": _fixture_time(item.at, anchor), "reason": item.reason}
            for item in sorted(host.usage_misses, key=lambda m: m.subscription)
        ]
    return getattr(host, name)


def _runner_value(runner: Runner, name: str, anchor: datetime, usernames: Mapping[str, str]) -> object:
    if name == "last_seen":
        return None if runner.last_seen is None else _fixture_time(runner.last_seen, anchor)
    if name in BRAKES:
        return _brake_view(cast(Brake | None, getattr(runner, name)), anchor, usernames.get(name))
    if name == "capabilities":
        return [item.model_dump(mode="json") for item in runner.capabilities]
    if name == "declining":
        return [
            {
                "lever": item.lever,
                "detail": item.detail,
                "subscription": item.subscription,
                "until": None if item.until is None else _fixture_time(item.until, anchor),
            }
            for item in runner.declining
        ]
    if name == "bindings":
        return [{"project": item.project, "workspace": item.workspace} for item in runner.bindings]
    if name == "subscriptions":
        return None if runner.subscriptions is None else [item.model_dump(mode="json") for item in runner.subscriptions]
    if name == "usage_samples":
        return [_sample_view(item, anchor) for item in sorted(runner.usage_samples, key=lambda s: s.subscription)]
    if name == "usage_misses":
        return [
            {"subscription": item.subscription, "at": _fixture_time(item.at, anchor), "reason": item.reason}
            for item in sorted(runner.usage_misses, key=lambda m: m.subscription)
        ]
    return getattr(runner, name)


def _runner_views(
    runner: Runner, held: _Held, anchor: datetime, snapshot: RunnersSnapshot, usernames: Mapping[str, str]
) -> tuple[dict[str, object], dict[str, object]]:
    declared: dict[str, object] = {}
    for name in runner.model_fields_set - {"key"}:
        if name == "last_seen" and runner.last_seen is not None and is_relative(runner.last_seen):
            continue
        declared[name] = _runner_value(runner, name, anchor, usernames)
    row = held.row
    host_keys = {
        entry.minted_id: key for (kind, key), entry in snapshot.ledger.items() if kind == "host" and entry.minted_id
    }
    capabilities = cast(list[dict[str, object]], _json_list(row["capabilities"]))
    declining = cast(list[dict[str, object]], _json_list(row["declining"]))
    bindings = cast(list[dict[str, object]], _json_list(row["bindings"]))
    served = cast(list[dict[str, object]], _json_list(row["projects"]))
    env: dict[str, object] = {
        "name": row["name"],
        "presence": presence_of(row["registered_at"], row["last_seen_at"], snapshot.instant, snapshot.cutoff),
        "last_seen": _held_time(row["last_seen_at"]),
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
        "fleet_paused": _held_brake(held.brakes.get("fleet_paused"), "paused"),
        "local_paused": _held_brake(held.brakes.get("local_paused"), "paused"),
        "retired": _held_brake(held.brakes.get("retired"), "retired"),
        "host": None if row["host_id"] is None else host_keys.get(str(row["host_id"]), row["host_id"]),
        "subscription": row["subscription"],
        "bindings": [{"project": item.get("project"), "workspace": item.get("workspace_id")} for item in bindings],
        "agents": row["agents"],
        "subscriptions": _roster(row["subscriptions"]),
        "projects": [item.get("entry") for item in served],
        "usage_samples": _held_samples(held.samples),
        "usage_misses": _held_misses(held.misses),
    }
    return declared, env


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
                    where = document.location((field_name, index))
                    if kind == "runner" and record.key == "self":
                        raise ApplicationRefusal(f"{where}: runner key self is reserved for the env's own runner")
                    if (kind, record.key) in seen:
                        raise ApplicationRefusal(f"{where}: duplicate {kind} key {record.key}")
                    seen.add((kind, record.key))
                    for path, value in _times(record):
                        if not is_relative(value):
                            try:
                                resolve_invitation_time(value, datetime(1970, 1, 1, tzinfo=UTC))
                            except ValueError as exc:
                                raise ApplicationRefusal(
                                    f"{document.location((field_name, index, *path))}: {exc}"
                                ) from None
            for index, host in enumerate(fixture.hosts):
                roster = frozenset(item.slug for item in host.subscriptions)
                _usage_checks(document, ("hosts", index), roster, host.usage_samples, host.usage_misses)
            for index, runner in enumerate(fixture.runners):
                path = ("runners", index)
                declared = runner.model_fields_set
                forbidden, role = (
                    (HOSTLESS_FIELDS, "hosted") if runner.host is not None else (HOSTED_FIELDS, "host-less")
                )
                for name in forbidden:
                    if name in declared:
                        raise ApplicationRefusal(
                            f"{document.location((*path, name))}: a {role} runner cannot set {name}"
                        )
                if runner.fleet_paused is not None and runner.fleet_paused.reason is not None:
                    raise ApplicationRefusal(
                        f"{document.location((*path, 'fleet_paused', 'reason'))}: a fleet pause carries no reason"
                    )
                roster = None if runner.subscriptions is None else frozenset(s.slug for s in runner.subscriptions)
                _usage_checks(document, path, roster, runner.usage_samples, runner.usage_misses)

    def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
        del prefix  # Prefixing has already rewritten every key and reference.
        fixtures = list(_documents(documents))
        if not any(fixture.hosts or fixture.runners for _, fixture in fixtures):
            return ApplicationPlan((), ())
        snapshot = self._reader.snapshot()
        instant = snapshot.instant
        hosts_by_id = {str(row["host_id"]): row for row in snapshot.hosts}
        runners_by_id = {str(row["runner_id"]): row for row in snapshot.runners}

        def held_row(kind: str, key: str) -> Row | None:
            entry = snapshot.ledger.get((kind, key))
            if entry is None or entry.minted_id is None:
                return None
            return (hosts_by_id if kind == "host" else runners_by_id).get(entry.minted_id)

        declared_hosts = {host.key: host for _, fixture in fixtures for host in fixture.hosts}

        def host_roster(key: str) -> tuple[frozenset[str], frozenset[str]] | None:
            host = declared_hosts.get(key)
            if host is not None:
                return (
                    frozenset(item.slug for item in host.subscriptions),
                    frozenset(item.workspace_id for item in host.workspaces),
                )
            row = held_row("host", key)
            if row is None:
                return None
            subscriptions = cast(list[dict[str, object]], _json_list(row["subscriptions"]))
            workspaces = cast(list[dict[str, object]], _json_list(row["workspaces"]))
            return (
                frozenset(str(item["slug"]) for item in subscriptions),
                frozenset(str(item["workspace_id"]) for item in workspaces),
            )

        def check_offline(document: Document, path: tuple[str | int, ...], record: Host | Runner) -> None:
            if record.presence != "offline":
                return
            seen = resolve_invitation_time(record.last_seen or DEFAULT_OFFLINE_LAST_SEEN, instant)
            if instant - seen <= snapshot.cutoff:
                where = document.location((*path, "last_seen" if record.last_seen is not None else "presence"))
                raise ApplicationRefusal(
                    f"{where}: offline {record.key} last_seen must be older than the env's offline cutoff "
                    f"({int(snapshot.cutoff.total_seconds())}s)"
                )

        usernames: dict[str, dict[str, str]] = {}
        for document, fixture in fixtures:
            for index, host in enumerate(fixture.hosts):
                check_offline(document, ("hosts", index), host)
            for index, runner in enumerate(fixture.runners):
                path = ("runners", index)
                check_offline(document, path, runner)
                if runner.host is not None:
                    roster = host_roster(runner.host)
                    if roster is None:
                        raise ApplicationRefusal(
                            f"{document.location((*path, 'host'))}: unresolved host reference {runner.host}"
                        )
                    subscriptions, workspaces = roster
                    if runner.subscription is not None and runner.subscription not in subscriptions:
                        raise ApplicationRefusal(
                            f"{document.location((*path, 'subscription'))}: subscription {runner.subscription} "
                            f"is not in host {runner.host}'s roster"
                        )
                    for position, binding in enumerate(runner.bindings):
                        if binding.workspace not in workspaces:
                            raise ApplicationRefusal(
                                f"{document.location((*path, 'bindings', position, 'workspace'))}: workspace "
                                f"{binding.workspace} is not one host {runner.host} declares"
                            )
                references = [((*path, "projects", position), slug) for position, slug in enumerate(runner.projects)]
                references += [
                    ((*path, "bindings", position, "project"), binding.project)
                    for position, binding in enumerate(runner.bindings)
                ]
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
                usernames[runner.key] = resolved

        samples_by: dict[tuple[str, str], list[Row]] = {}
        for owner, rows in (
            ("host_id", snapshot.host_samples),
            ("host_id", snapshot.host_misses),
            ("runner_id", snapshot.runner_samples),
            ("runner_id", snapshot.runner_misses),
        ):
            for row in rows:
                table = "samples" if "sampled_at" in row else "misses"
                samples_by.setdefault((table, str(row[owner])), []).append(row)
        fleet = newest(snapshot.fleet_pauses, "runner_id")
        local = newest(snapshot.local_pauses, "runner_id")
        lifecycle = newest(snapshot.lifecycles, "runner_id")

        intentions: list[Intention] = []
        differences: list[Difference] = []
        for host in (host for _, fixture in fixtures for host in fixture.hosts):
            row = held_row("host", host.key)
            entry = snapshot.ledger.get(("host", host.key))
            if row is None:
                intentions.append(_create("host", host.key, host, entry, {}))
                continue
            identity = str(row["host_id"])
            held = _Held(row, samples_by.get(("samples", identity), ()), samples_by.get(("misses", identity), ()))
            declared, env = _host_views(host, held, instant, snapshot)
            found = _compare("host", host.key, declared, env)
            differences.extend(found)
            intentions.append(_held_intention("host", host.key, identity, entry, found, host))
        created_hosts = {item.key for item in intentions if item.action == "create"}
        for runner in (runner for _, fixture in fixtures for runner in fixture.runners):
            row = held_row("runner", runner.key)
            entry = snapshot.ledger.get(("runner", runner.key))
            names = usernames.get(runner.key, {})
            context: dict[str, object] = {"usernames": names}
            host_row = None if runner.host is None else held_row("host", runner.host)
            if host_row is not None and runner.host not in created_hosts:
                context["host_id"] = str(host_row["host_id"])
            if row is None:
                intentions.append(_create("runner", runner.key, runner, entry, context))
                continue
            identity = str(row["runner_id"])
            brakes = {
                "fleet_paused": fleet.get(identity),
                "local_paused": local.get(identity),
                "retired": lifecycle.get(identity),
            }
            held = _Held(
                row, samples_by.get(("samples", identity), ()), samples_by.get(("misses", identity), ()), brakes
            )
            declared, env = _runner_views(runner, held, instant, snapshot, names)
            found = _compare("runner", runner.key, declared, env, BRAKES)
            differences.extend(found)
            intentions.append(_held_intention("runner", runner.key, identity, entry, found, runner))
        return ApplicationPlan(tuple(intentions), tuple(differences))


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
