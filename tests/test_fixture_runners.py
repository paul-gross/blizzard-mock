"""Runners planning against read-only snapshots: step-3 refusals at their line, creation, and reconciliation."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

import pytest

from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.application import (
    ApplicationPlan,
    ApplicationRefusal,
    DeclarationView,
    Document,
    plan_application,
)
from blizzard_mock.mock_data.domain.fixture.models import Person, RunnersFixture
from blizzard_mock.mock_data.domain.fixture.persistence import LedgerEntry
from blizzard_mock.mock_data.domain.fixture.runner_records import compose_host, compose_runner
from blizzard_mock.mock_data.domain.fixture.runners import RunnersHandler, RunnersSnapshot
from blizzard_mock.mock_data.internal.fixture_loader import parse_fixture
from blizzard_mock.mock_data.internal.fixture_locations import fixture_locations

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
CUTOFF = timedelta(seconds=300)

WORLD = """\
fixture: 1
kind: runners
name: fleet
hosts:
  - key: rack-a
    name: rack-a
    presence: online
    workspaces: [{workspace_id: ws, env_capacity: 2}]
    subscriptions: [{slug: max, name: Max, provider: anthropic}]
runners:
  - key: box
    name: box
    host: rack-a
    presence: online
    subscription: max
    bindings: [{project: default, workspace: ws}]
    agents: 1
  - key: solo
    name: solo
    presence: online
    fleet_paused: {at: -1h, by: dana}
    subscriptions: [{slug: own, name: Own, provider: openai}]
    projects: [default]
    usage_samples: [{subscription: own, at: -5m, windows: [{window: 5h, utilization_pct: 10.0, resets_at: +1h}]}]
"""


class Reader:
    def __init__(self, snapshot: RunnersSnapshot) -> None:
        self.value = snapshot
        self.calls = 0

    def snapshot(self) -> RunnersSnapshot:
        self.calls += 1
        return self.value


def document(text: str, source: str = "runners.yaml") -> Document:
    fixture = parse_fixture(text, source, {})
    lines = fixture_locations(text, source).lines

    def line_for(parts: tuple[str | int, ...]) -> int:
        while parts not in lines and parts:
            parts = parts[:-1]
        return lines.get(parts, 1)

    return Document(source, fixture, line_for)


def line_of(text: str, needle: str) -> int:
    return text.splitlines().index(needle) + 1


def empty(**changes: Any) -> RunnersSnapshot:
    defaults: dict[str, Any] = {
        "instant": NOW,
        "cutoff": CUTOFF,
        "projects": {"default": "proj_1"},
        "people": {"dana": "dana"},
    }
    return RunnersSnapshot(**{**defaults, **changes})


def plan(text: str, state: RunnersSnapshot, reader: Reader | None = None) -> ApplicationPlan:
    return plan_application([document(text)], {"runners": RunnersHandler(reader or Reader(state))})


def held(text: str, ledger_state: Literal["pending", "done"] = "done") -> RunnersSnapshot:
    """The snapshot an env holds after the fixture's rows were written, at ``NOW``."""
    fixture = cast(RunnersFixture, document(text).fixture)
    ledger: dict[tuple[str, str], LedgerEntry] = {}
    rows: list[FactRow] = []
    for host in fixture.hosts:
        identity = f"hs_{host.key}"
        ledger[("host", host.key)] = LedgerEntry(
            "ten", "host", host.key, "hub", identity, None, ledger_state, NOW.isoformat()
        )
        rows += compose_host(host, identity, "hash", NOW)
    for runner in fixture.runners:
        identity = f"rn_{runner.key}"
        ledger[("runner", runner.key)] = LedgerEntry(
            "ten", "runner", runner.key, "hub", identity, None, ledger_state, NOW.isoformat()
        )
        rows += compose_runner(
            runner,
            identity,
            "hash",
            NOW,
            host_id=None if runner.host is None else f"hs_{runner.host}",
            project_ids={"default": "proj_1"},
            usernames={"fleet_paused": "dana"} if runner.fleet_paused and runner.fleet_paused.by else {},
        )
    tables: dict[str, list[Mapping[str, object]]] = {}
    for index, row in enumerate(rows):
        tables.setdefault(row.table, []).append({"id": index, **row.values})

    def of(table: str) -> Sequence[Mapping[str, object]]:
        return tables.get(table, [])

    return empty(
        ledger=ledger,
        hosts=of("hosts"),
        runners=of("runner_registrations"),
        fleet_pauses=of("runner_pause_facts"),
        local_pauses=of("runner_local_pause_facts"),
        lifecycles=of("runner_lifecycle_facts"),
        runner_samples=of("runner_external_usage"),
        runner_misses=of("runner_external_usage_misses"),
        host_samples=of("host_external_usage"),
        host_misses=of("host_external_usage_misses"),
    )


def test_absent_records_plan_creation_with_resolved_brake_usernames() -> None:
    result = plan(WORLD, empty())
    assert [(item.kind, item.key, item.action) for item in result.intentions] == [
        ("host", "rack-a", "create"),
        ("runner", "box", "create"),
        ("runner", "solo", "create"),
    ]
    assert result.intentions[2].context["usernames"] == {"fleet_paused": "dana"}
    assert result.differences == ()


def test_same_apply_declarations_resolve_before_the_env() -> None:
    reader = Reader(empty(projects={}, people={}))
    handler = RunnersHandler(reader)
    dana = Person(key="dana", username="p-dana", display_name="Dana", email="dana@example.com", role="admin")
    declarations = DeclarationView({("project", None, "default"): object(), ("person", None, "dana"): dana})
    result = handler.plan([document(WORLD)], "", declarations)
    assert result.intentions[2].context["usernames"] == {"fleet_paused": "p-dana"}


def test_a_held_identical_record_plans_nothing() -> None:
    result = plan(WORLD, held(WORLD))
    assert {item.action for item in result.intentions} == {"unchanged"}
    assert result.differences == ()


def test_legacy_workspace_defaults_to_one_but_changed_claim_limit_is_unreconciled() -> None:
    state = held(WORLD)
    legacy = replace(
        state,
        hosts=[{**row, "workspaces": json.dumps([{"workspace_id": "ws", "env_capacity": 2}])} for row in state.hosts],
    )
    assert plan(WORLD, legacy).differences == ()
    changed = WORLD.replace("env_capacity: 2", "env_capacity: 2, claim_limit: 0")
    differences = plan(changed, legacy).differences
    assert [(d.kind, d.field, d.env, d.fixture) for d in differences] == [
        (
            "host",
            "workspaces",
            [{"workspace_id": "ws", "env_capacity": 2, "claim_limit": 1}],
            [{"workspace_id": "ws", "env_capacity": 2, "claim_limit": 0}],
        )
    ]


def test_a_pending_held_record_is_adopted_so_the_batch_marks_it_done() -> None:
    result = plan(WORLD, held(WORLD, "pending"))
    assert {item.action for item in result.intentions} == {"adopt"}


def test_a_ledger_row_whose_record_the_store_lost_is_created_again() -> None:
    state = replace(held(WORLD), hosts=(), runners=())
    assert {item.action for item in plan(WORLD, state).intentions} == {"create"}


@pytest.mark.parametrize(
    ("before", "after", "field"),
    [
        (
            "    presence: online\n    subscription: max",
            "    presence: never-connected\n    subscription: max",
            "presence",
        ),
        ("    agents: 1\n", "    agents: 1\n    fleet_paused: {at: -1h}\n", "fleet_paused"),
        ("    fleet_paused: {at: -1h, by: dana}", "    fleet_paused: {at: -1h, by: erin}", "fleet_paused.by"),
        ("    agents: 1\n", "    agents: 1\n    local_paused: {at: -1h, reason: quiet}\n", "local_paused"),
    ],
)
def test_a_held_difference_is_unreconciled_under_its_field(before: str, after: str, field: str) -> None:
    state = replace(held(WORLD), people={"dana": "dana", "erin": "erin"})
    result = plan(WORLD.replace(before, after, 1), state)
    assert [(d.kind, d.field) for d in result.differences] == [("runner", field)]
    assert [item.action for item in result.intentions if item.action == "unreconciled"] == ["unreconciled"]


def test_an_online_record_past_the_cutoff_reads_offline_when_held() -> None:
    state = replace(held(WORLD), instant=NOW + timedelta(hours=1))
    result = plan(WORLD, state)
    assert {(d.key, d.field, d.env, d.fixture) for d in result.differences} == {
        ("rack-a", "presence", "offline", "online"),
        ("box", "presence", "offline", "online"),
        ("solo", "presence", "offline", "online"),
    }


def refusal(text: str, needle: str, state: RunnersSnapshot | None = None, *, reads: int) -> str:
    reader = Reader(state or empty())
    with pytest.raises(ApplicationRefusal) as raised:
        plan(text, reader.value, reader)
    assert str(raised.value).startswith(f"runners.yaml:{line_of(text, needle)}: "), str(raised.value)
    assert reader.calls == reads
    return str(raised.value)


def test_duplicate_and_reserved_keys_are_refused_before_any_read() -> None:
    duplicate = WORLD + "  - {key: box, name: again, presence: never-connected}\n"
    assert "duplicate runner key box" in refusal(
        duplicate, "  - {key: box, name: again, presence: never-connected}", reads=0
    )
    reserved = WORLD + "  - {key: self, name: me, presence: never-connected}\n"
    assert "reserved" in refusal(reserved, "  - {key: self, name: me, presence: never-connected}", reads=0)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("    agents: 1\n", "    agents: 1\n    projects: [default]\n"),
        (
            "    projects: [default]\n",
            "    projects: [default]\n    bindings: [{project: default, workspace: own-ws}]\n",
        ),
        ("    projects: [default]\n", "    projects: [default]\n    agents: 2\n"),
    ],
    ids=["hosted-sets-projects", "hostless-sets-bindings", "hostless-sets-agents"],
)
def test_a_runner_setting_the_other_roles_field_is_refused(before: str, after: str) -> None:
    text = WORLD.replace(before, after, 1)
    needle = next(line for line in after.splitlines() if line not in before.splitlines())
    assert "cannot set" in refusal(text, needle, reads=0)


def test_usage_outside_the_roster_or_repeated_is_refused() -> None:
    sample = "    usage_samples: [{subscription: own, at: -5m, windows: [{window: 5h, utilization_pct: 10.0, resets_at: +1h}]}]"
    outside = WORLD.replace(sample, sample.replace("subscription: own", "subscription: max"))
    refusal(outside, outside.splitlines()[line_of(WORLD, sample) - 1], reads=0)
    rosterless = WORLD.replace("    subscriptions: [{slug: own, name: Own, provider: openai}]\n", "")
    refusal(rosterless, sample, reads=0)
    miss = "    usage_misses: [{subscription: own, at: -1m, reason: credential_lapsed}, {subscription: own, at: -2m, reason: credential_lapsed}]"
    repeated = WORLD + miss + "\n"
    assert "second usage miss" in refusal(repeated, miss, reads=0)


def test_a_hosted_subscription_outside_the_hosts_roster_is_refused() -> None:
    text = WORLD.replace("    subscription: max", "    subscription: other", 1)
    assert "roster" in refusal(text, "    subscription: other", reads=1)


def test_a_hosted_subscription_resolves_against_a_held_host() -> None:
    text = "fixture: 1\nkind: runners\nname: fleet\nrunners:\n" + WORLD.split("runners:\n")[1]
    state = replace(held(WORLD), runners=())
    result = plan(text, state)
    box = next(item for item in result.intentions if item.key == "box")
    assert (box.action, box.context["host_id"]) == ("create", "hs_rack-a")
    refused = text.replace("    subscription: max", "    subscription: other", 1)
    refusal(refused, "    subscription: other", state, reads=1)


def test_a_binding_to_an_undeclared_workspace_is_refused() -> None:
    text = WORLD.replace(
        "    bindings: [{project: default, workspace: ws}]", "    bindings: [{project: default, workspace: nope}]"
    )
    assert "workspace nope" in refusal(text, "    bindings: [{project: default, workspace: nope}]", reads=1)


def test_an_offline_last_seen_younger_than_the_cutoff_is_refused() -> None:
    text = WORLD.replace(
        "    presence: online\n    subscription: max",
        "    presence: offline\n    last_seen: -1h\n    subscription: max",
    )
    refusal(text, "    last_seen: -1h", empty(cutoff=timedelta(hours=2)), reads=1)
    assert plan(text, empty(cutoff=timedelta(minutes=5))).intentions
    defaulted = WORLD.replace(
        "    presence: online\n    subscription: max", "    presence: offline\n    subscription: max"
    )
    refusal(defaulted, "    presence: offline", empty(cutoff=timedelta(hours=9)), reads=1)


@pytest.mark.parametrize(
    ("before", "after", "kind"),
    [
        ("    host: rack-a\n", "    host: rack-b\n", "host"),
        ("    projects: [default]", "    projects: [elsewhere]", "project"),
        (
            "    bindings: [{project: default, workspace: ws}]",
            "    bindings: [{project: elsewhere, workspace: ws}]",
            "project",
        ),
        ("    fleet_paused: {at: -1h, by: dana}", "    fleet_paused: {at: -1h, by: nobody}", "person"),
    ],
)
def test_an_unresolved_reference_is_refused_at_its_line(before: str, after: str, kind: str) -> None:
    text = WORLD.replace(before, after, 1)
    assert f"unresolved {kind} reference" in refusal(text, after.rstrip("\n"), reads=1)


def test_an_absolute_time_without_a_timezone_is_refused() -> None:
    text = WORLD.replace(
        "    fleet_paused: {at: -1h, by: dana}", "    fleet_paused: {at: '2026-01-01T00:00:00', by: dana}"
    )
    assert "timezone" in refusal(text, "    fleet_paused: {at: '2026-01-01T00:00:00', by: dana}", reads=0)


@pytest.mark.parametrize(
    ("before", "after", "message"),
    [
        ("    fleet_paused: {at: -1h, by: dana}", "    fleet_paused: {at: -1h, reason: busy}", "carries no reason"),
        ("    agents: 1\n", "    agents: 1\n    retired: {at: -1h, reason: gone}\n", "carries no reason"),
        ("    projects: [default]", "    projects: [default, default]", "second projects entry"),
    ],
    ids=["fleet-pause-reason", "retirement-reason", "repeated-project"],
)
def test_a_field_the_store_cannot_hold_as_declared_is_refused(before: str, after: str, message: str) -> None:
    text = WORLD.replace(before, after, 1)
    needle = next(line for line in after.splitlines() if line not in before.splitlines())
    assert message in refusal(text, needle, reads=0)


SECOND_HOST = "  - {key: rack-b, name: rack-a, presence: never-connected}\n"


def test_a_second_live_host_under_one_name_is_refused() -> None:
    declared = WORLD.replace("runners:\n", SECOND_HOST + "runners:\n", 1)
    assert "second live host" in refusal(declared, SECOND_HOST.rstrip("\n"), reads=1)
    alone = "fixture: 1\nkind: runners\nname: other\nhosts:\n" + SECOND_HOST
    state = held(WORLD)
    assert "held by another live host" in refusal(alone, SECOND_HOST.rstrip("\n"), state, reads=1)
    retired = replace(state, host_lifecycles=({"id": 1, "host_id": "hs_rack-a", "retired": True},))
    assert [item.action for item in plan(alone, retired).intentions] == ["create"]


def test_a_cleared_brake_reads_as_not_set() -> None:
    state = held(WORLD)
    cleared = replace(state, fleet_pauses=[{**row, "paused": False} for row in state.fleet_pauses])
    assert [(d.key, d.field, d.env) for d in plan(WORLD, cleared).differences] == [("solo", "fleet_paused", None)]
    unpaused = WORLD.replace("    fleet_paused: {at: -1h, by: dana}\n", "")
    assert plan(unpaused, cleared).differences == ()
