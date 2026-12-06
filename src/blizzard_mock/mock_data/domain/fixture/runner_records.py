"""The runners kind's store contribution: hosts and runners as the hub's own paths would leave their rows.

Column encodings follow the hub store adapter (``runner_registry_store.record_registration``,
``host_registry_store.record_report``, and the ``*_external_usage*`` writers).
"""

import json
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import cast

from ..facts import FactRow
from ..hub.runner_pause_seed import compose_runner_pause
from ..hub.runner_registration_seed import compose_runner_registration
from ..hub.runner_subscription_seed import (
    compose_declared_roster,
    compose_subscription_miss,
    compose_subscription_sample,
)
from ..ids import HOST_PREFIX, RUNNER_PREFIX
from .application import Intention
from .models import Brake, Host, Runner, Subscription, UsageMiss, UsageSample
from .persistence import EntropyNeed, LedgerEntry, StoreBatch, StoreInputs
from .runners import BRAKES, DEFAULT_OFFLINE_LAST_SEEN, window_seconds
from .time import resolve_invitation_time

#: Who a seeded host or runner, and a brake that names no person, is recorded as set by.
OPERATOR = "operator"


def _at(value: str, anchor: datetime) -> datetime:
    return resolve_invitation_time(value, anchor)


def _seen(record: Host | Runner, anchor: datetime) -> datetime | None:
    """The instant a record was last seen, and registered: none while never connected."""
    if record.presence == "never-connected":
        return None
    if record.presence == "online":
        return anchor.astimezone(UTC)
    return _at(record.last_seen or DEFAULT_OFFLINE_LAST_SEEN, anchor)


def added_at(record: Host | Runner, anchor: datetime) -> datetime:
    """The earliest instant the record declares, else ``anchor``: a record is added before anything it holds."""
    instants = [anchor.astimezone(UTC)]
    seen = _seen(record, anchor)
    if seen is not None:
        instants.append(seen)
    instants += [_at(item.at, anchor) for item in [*record.usage_samples, *record.usage_misses]]
    if isinstance(record, Runner):
        instants += [_at(brake.at, anchor) for brake in _brakes(record)]
    return min(instants)


def _brakes(runner: Runner) -> Iterator[Brake]:
    for name in BRAKES:
        brake = cast(Brake | None, getattr(runner, name))
        if brake is not None:
            yield brake


def _windows(sample: UsageSample, anchor: datetime) -> list[dict[str, object]]:
    return [
        {
            "window": window.window,
            "utilization_pct": window.utilization_pct,
            "resets_at": _at(window.resets_at, anchor).isoformat(),
            "window_seconds": window_seconds(window.window, window.window_seconds),
        }
        for window in sample.windows
    ]


def _names(subscriptions: Sequence[Subscription] | None) -> dict[str, str]:
    return {item.slug: item.name for item in subscriptions or []}


def _usage_rows(
    owner: str,
    identity: str,
    roster: Sequence[Subscription] | None,
    samples: Sequence[UsageSample],
    misses: Sequence[UsageMiss],
    anchor: datetime,
) -> list[FactRow]:
    names = _names(roster)
    rows: list[FactRow] = []
    for sample in samples:
        at = _at(sample.at, anchor)
        row = compose_subscription_sample(
            runner_id=identity,
            slug=sample.subscription,
            name=names[sample.subscription],
            sampled_at=at,
            windows=_windows(sample, anchor),
            fingerprint=sample.fingerprint,
        )
        rows.append(_owned(row, owner, identity))
    for miss in misses:
        at = _at(miss.at, anchor)
        row = compose_subscription_miss(
            runner_id=identity, slug=miss.subscription, name=names[miss.subscription], missed_at=at, reason=miss.reason
        )
        rows.append(_owned(row, owner, identity))
    return rows


def _owned(row: FactRow, owner: str, identity: str) -> FactRow:
    """A usage row moved to its owner's table: a host's usage sits in ``host_external_usage*`` under ``host_id``."""
    if owner == "runner":
        return row
    values = {name: value for name, value in row.values.items() if name != "runner_id"}
    return FactRow(row.table.replace("runner_", "host_", 1), {"host_id": identity, **values})


def compose_host(host: Host, identity: str, token_hash: str | None, anchor: datetime) -> list[FactRow]:
    """A host's ``hosts`` row and its own usage samples and misses."""
    seen = _seen(host, anchor)
    registered = seen is not None
    row = FactRow(
        "hosts",
        {
            "host_id": identity,
            "name": host.name,
            "added_at": added_at(host, anchor),
            "added_by": OPERATOR,
            "registered_at": seen,
            "last_seen_at": seen,
            "redirect_uris": json.dumps([]) if registered else None,
            "urls": json.dumps([]) if registered else None,
            "workspaces": json.dumps(
                [{"workspace_id": item.workspace_id, "env_capacity": item.env_capacity} for item in host.workspaces]
            ),
            "subscriptions": compose_declared_roster(
                [(item.slug, item.name, item.provider) for item in host.subscriptions]
            ),
            "token_hash": token_hash if registered else None,
        },
    )
    return [row, *_usage_rows("host", identity, host.subscriptions, host.usage_samples, host.usage_misses, anchor)]


def compose_runner(
    runner: Runner,
    identity: str,
    token_hash: str | None,
    anchor: datetime,
    *,
    host_id: str | None,
    project_ids: Mapping[str, str],
    usernames: Mapping[str, str],
) -> list[FactRow]:
    """A runner's ``runner_registrations`` row, its brakes, and its own usage samples and misses."""
    seen = _seen(runner, anchor)
    registered = seen is not None
    hosted = runner.host is not None
    roster = (
        None
        if runner.subscriptions is None
        else compose_declared_roster([(item.slug, item.name, item.provider) for item in runner.subscriptions])
    )
    # A hosted runner serves its bindings' projects, as the hub derives them at registration; a host-less runner's
    # declaration is always written, so the store never stamps the tenant's project in its place.
    served = [binding.project for binding in runner.bindings] if hosted else runner.projects
    base = compose_runner_registration(
        runner_id=identity, name=runner.name, added_at=added_at(runner, anchor), workspace_id=None, subscriptions=roster
    )
    registration = FactRow(
        base.table,
        {
            **base.values,
            "added_by": OPERATOR,
            "workspace_id": runner.key if registered else None,
            "registered_at": seen,
            "last_seen_at": seen,
            "token_hash": token_hash if registered else None,
            "capabilities": json.dumps(
                [
                    {
                        "harness_id": item.harness_id,
                        "version": item.version,
                        "tiers": [],
                        "supported_models": item.supported_models,
                        "default": item.default,
                        "available": item.available,
                    }
                    for item in runner.capabilities
                ]
            )
            if runner.capabilities
            else None,
            "gates": json.dumps(runner.gates) if runner.gates else None,
            "projects": json.dumps(
                [{"entry": slug, "project_id": project_ids[slug]} for slug in dict.fromkeys(served)]
            ),
            "host_id": host_id,
            "bindings": json.dumps(
                [{"project": item.project, "workspace_id": item.workspace} for item in runner.bindings]
            )
            if hosted
            else None,
            "subscription": runner.subscription,
            "agents": runner.agents,
            "declining": json.dumps(
                [
                    {
                        "lever": item.lever,
                        "detail": item.detail,
                        "subscription": item.subscription,
                        "until": None if item.until is None else _at(item.until, anchor).isoformat(),
                    }
                    for item in runner.declining
                ]
            )
            if runner.declining
            else None,
            "reported_version": runner.version,
            "version_refusal": runner.version_refused,
            "version_judged_at": seen,
        },
    )
    rows = [registration]
    if runner.fleet_paused is not None:
        rows.append(
            compose_runner_pause(
                runner_id=identity,
                local=False,
                set_at=_at(runner.fleet_paused.at, anchor),
                set_by=usernames.get("fleet_paused", OPERATOR),
            )
        )
    if runner.local_paused is not None:
        rows.append(
            compose_runner_pause(
                runner_id=identity,
                local=True,
                reason=runner.local_paused.reason,
                set_at=_at(runner.local_paused.at, anchor),
                set_by=usernames.get("local_paused", OPERATOR),
            )
        )
    if runner.retired is not None:
        rows.append(
            FactRow(
                "runner_lifecycle_facts",
                {
                    "runner_id": identity,
                    "retired": True,
                    "set_at": _at(runner.retired.at, anchor),
                    "set_by": usernames.get("retired", OPERATOR),
                },
            )
        )
    rows += _usage_rows("runner", identity, runner.subscriptions, runner.usage_samples, runner.usage_misses, anchor)
    return rows


def _work(
    intentions: Sequence[Intention], tenant: str, ledger: Mapping[tuple[str, str, str, str], LedgerEntry]
) -> Iterator[tuple[Intention, LedgerEntry | None]]:
    for item in intentions:
        if item.kind not in RunnersRecords.kinds or item.action not in {"create", "adopt"}:
            continue
        previous = ledger.get((tenant, item.kind, item.key, "hub"))
        if previous is not None and previous.state == "done":
            previous = None
        yield item, previous


def _record(item: Intention) -> Host | Runner:
    return cast(Host | Runner, item.context["record"])


class RunnersRecords:
    """Hosts and runners the plan creates, as rows and pending ledger reservations; an adopted pending one is
    reserved again so the batch marks it done."""

    kinds = frozenset({"host", "runner"})

    def entropy(
        self,
        intentions: Sequence[Intention],
        tenant: str,
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    ) -> tuple[EntropyNeed, ...]:
        needs: list[EntropyNeed] = []
        for item, _ in _work(intentions, tenant, ledger):
            if item.action != "create":
                continue
            prefix = "" if item.context.get("id") else HOST_PREFIX if item.kind == "host" else RUNNER_PREFIX
            token = _record(item).presence != "never-connected"
            if prefix or token:
                needs.append(EntropyNeed(item.kind, item.key, prefix, token))
        return tuple(needs)

    def compose(
        self,
        intentions: Sequence[Intention],
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
        inputs: StoreInputs,
    ) -> StoreBatch:
        timestamp = inputs.instant.isoformat()
        work = list(_work(intentions, inputs.tenant, ledger))
        ids = {
            (item.kind, item.key): str(item.context.get("id") or inputs.identities[(item.kind, item.key)])
            for item, _ in work
        }
        rows: list[FactRow] = []
        entries: list[LedgerEntry] = []
        for item, previous in work:
            identity = ids[(item.kind, item.key)]
            entries.append(
                LedgerEntry(
                    inputs.tenant,
                    item.kind,
                    item.key,
                    "hub",
                    identity,
                    None,
                    "pending",
                    previous.created_at if previous else timestamp,
                )
            )
            if item.action != "create":
                continue
            anchor = datetime.fromisoformat(previous.created_at) if previous else inputs.instant
            token_hash = inputs.token_hashes.get((item.kind, item.key))
            record = _record(item)
            if isinstance(record, Host):
                rows += compose_host(record, identity, token_hash, anchor)
                continue
            host_id = item.context.get("host_id")
            if host_id is None and record.host is not None:
                host_id = ids[("host", record.host)]
            project_ids = {key: value for (kind, key), value in inputs.hub_ids.items() if kind == "project"}
            rows += compose_runner(
                record,
                identity,
                token_hash,
                anchor,
                host_id=None if host_id is None else str(host_id),
                project_ids=project_ids,
                usernames=cast(Mapping[str, str], item.context.get("usernames", {})),
            )
        return StoreBatch(rows, entries)


def drift_shapes(instant: datetime, tenant: str) -> list[FactRow]:
    """One row of every table and column the runners kind writes, stamped with the tenant as the store stamps it, for
    the store's drift check before any write."""
    host = Host.model_validate(
        {
            "key": "shape",
            "name": "shape",
            "presence": "online",
            "subscriptions": [{"slug": "s", "name": "s", "provider": "p"}],
            "usage_samples": [{"subscription": "s", "at": "now", "windows": [], "fingerprint": "f"}],
            "usage_misses": [{"subscription": "s", "at": "now", "reason": "credential_lapsed"}],
        }
    )
    runner = Runner.model_validate(
        {
            "key": "shape",
            "name": "shape",
            "presence": "online",
            "fleet_paused": {"at": "now"},
            "local_paused": {"at": "now"},
            "retired": {"at": "now"},
            "subscriptions": [{"slug": "s", "name": "s", "provider": "p"}],
            "usage_samples": [{"subscription": "s", "at": "now", "windows": [], "fingerprint": "f"}],
            "usage_misses": [{"subscription": "s", "at": "now", "reason": "credential_lapsed"}],
        }
    )
    rows = [
        *compose_host(host, "", "", instant),
        *compose_runner(runner, "", "", instant, host_id=None, project_ids={}, usernames={}),
    ]
    return [FactRow(row.table, {**row.values, "tenant_id": tenant}) for row in rows]
