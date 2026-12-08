"""Runners row composition at an injected instant, and the store contribution's entropy and ledger reservations."""

import json
from datetime import UTC, datetime, timedelta

from blizzard_mock.mock_data.domain.facts import FactRow
from blizzard_mock.mock_data.domain.fixture.application import Intention
from blizzard_mock.mock_data.domain.fixture.models import Host, Runner
from blizzard_mock.mock_data.domain.fixture.persistence import EntropyNeed, LedgerEntry, StoreInputs
from blizzard_mock.mock_data.domain.fixture.runner_records import RunnersRecords, compose_host, compose_runner

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


def runner(**fields: object) -> Runner:
    return Runner.model_validate({"key": "r", "name": "r", **fields})


def registration(rows: list[FactRow]) -> dict[str, object]:
    return dict(next(row for row in rows if row.table == "runner_registrations").values)


def compose(record: Runner) -> list[FactRow]:
    return compose_runner(
        record,
        "rn_1",
        "hash",
        NOW,
        host_id=None,
        project_ids={"default": "proj_1", "billing": "proj_2"},
        usernames={},
    )


def test_online_is_registered_and_last_seen_at_the_instant() -> None:
    row = registration(compose(runner(presence="online")))
    assert (row["registered_at"], row["last_seen_at"], row["token_hash"]) == (NOW, NOW, "hash")
    assert row["workspace_id"] == "r"


def test_offline_defaults_to_eight_hours_ago_or_takes_the_declared_last_seen() -> None:
    row = registration(compose(runner(presence="offline")))
    assert row["last_seen_at"] == row["registered_at"] == NOW - timedelta(hours=8)
    assert row["token_hash"] == "hash"
    row = registration(compose(runner(presence="offline", last_seen="2026-05-01T00:00:00Z")))
    assert row["last_seen_at"] == datetime(2026, 5, 1, tzinfo=UTC)
    assert row["added_at"] == datetime(2026, 5, 1, tzinfo=UTC)


def test_never_connected_has_no_connection_and_no_token() -> None:
    row = registration(compose(runner(presence="never-connected")))
    assert (row["registered_at"], row["last_seen_at"], row["workspace_id"], row["token_hash"]) == (
        None,
        None,
        None,
        None,
    )
    assert (
        compose_host(Host(key="h", name="h", presence="never-connected"), "hs_1", "hash", NOW)[0].values["token_hash"]
        is None
    )


def test_every_registered_host_carries_a_token_hash() -> None:
    for presence in ("online", "offline"):
        host = compose_host(Host(key="h", name="h", presence=presence), "hs_1", "hash", NOW)[0]
        assert host.values["token_hash"] == "hash"


def test_host_workspaces_write_default_and_explicit_claim_limits() -> None:
    host = Host.model_validate(
        {
            "key": "h",
            "name": "h",
            "presence": "online",
            "workspaces": [
                {"workspace_id": "old", "env_capacity": 2},
                {"workspace_id": "multi", "env_capacity": 4, "claim_limit": 3},
                {"workspace_id": "none", "env_capacity": 1, "claim_limit": 0},
            ],
        }
    )
    row = compose_host(host, "hs_1", "hash", NOW)[0]
    assert json.loads(str(row.values["workspaces"])) == [
        {"workspace_id": "old", "env_capacity": 2, "claim_limit": 1},
        {"workspace_id": "multi", "env_capacity": 4, "claim_limit": 3},
        {"workspace_id": "none", "env_capacity": 1, "claim_limit": 0},
    ]


def test_rosters_projects_and_brakes_are_written_as_declared() -> None:
    rows = compose(
        runner(
            presence="online",
            subscriptions=[],
            projects=["billing"],
            fleet_paused={"at": "-2h"},
            local_paused={"at": "-1h", "reason": "quiet"},
            retired={"at": "-3h"},
        )
    )
    row = registration(rows)
    assert row["subscriptions"] == "[]"
    assert json.loads(str(row["projects"])) == [{"entry": "billing", "project_id": "proj_2"}]
    assert row["bindings"] is None
    assert row["added_at"] == NOW - timedelta(hours=3)
    assert row["added_by"] == "operator"
    brakes = {item.table: item.values for item in rows if item.table != "runner_registrations"}
    assert brakes["runner_pause_facts"]["set_by"] == "operator"
    assert brakes["runner_local_pause_facts"]["reason"] == "quiet"
    assert brakes["runner_lifecycle_facts"]["retired"] is True
    assert registration(compose(runner(presence="online")))["subscriptions"] is None
    assert registration(compose(runner(presence="online")))["projects"] == "[]"


def test_a_hosted_runner_serves_its_bindings_projects_once_in_order() -> None:
    record = runner(
        presence="online",
        host="h",
        subscription="max",
        agents=2,
        bindings=[
            {"project": "billing", "workspace": "ws"},
            {"project": "default", "workspace": "ws"},
            {"project": "billing", "workspace": "ws2"},
        ],
    )
    row = registration(compose(record))
    assert [item["entry"] for item in json.loads(str(row["projects"]))] == ["billing", "default"]
    assert json.loads(str(row["bindings"]))[0] == {"project": "billing", "workspace_id": "ws"}
    assert (row["subscription"], row["agents"]) == ("max", 2)


def test_a_hosts_usage_sits_in_its_own_tables() -> None:
    host = Host.model_validate(
        {
            "key": "h",
            "name": "h",
            "presence": "online",
            "subscriptions": [{"slug": "max", "name": "Max", "provider": "anthropic"}],
            "usage_samples": [
                {
                    "subscription": "max",
                    "at": "-10m",
                    "windows": [{"window": "5h", "utilization_pct": 42.0, "resets_at": "+1h"}],
                }
            ],
            "usage_misses": [{"subscription": "max", "at": "-5m", "reason": "credential_lapsed"}],
        }
    )
    rows = {row.table: row.values for row in compose_host(host, "hs_1", "hash", NOW)}
    sample = rows["host_external_usage"]
    assert (sample["host_id"], sample["name"], sample["sampled_at"]) == ("hs_1", "Max", NOW - timedelta(minutes=10))
    assert "runner_id" not in sample
    assert json.loads(str(sample["windows"])) == [
        {
            "window": "5h",
            "utilization_pct": 42.0,
            "resets_at": (NOW + timedelta(hours=1)).isoformat(),
            "window_seconds": 18000,
        }
    ]
    assert rows["host_external_usage_misses"]["reason"] == "credential_lapsed"


def test_contribution_mints_ids_and_tokens_and_reserves_ledger_rows() -> None:
    online = Host(key="h", name="h", presence="online")
    spare = runner(presence="never-connected")
    intentions = [
        Intention("host", "h", "create", context={"record": online, "id": None}),
        Intention("runner", "r", "create", context={"record": spare, "id": None, "usernames": {}}),
        Intention("runner", "kept", "unchanged", context={"record": spare, "id": "rn_kept"}),
    ]
    records = RunnersRecords()
    assert records.entropy(intentions, "ten", {}) == (
        EntropyNeed("host", "h", "hs", True),
        EntropyNeed("runner", "r", "rn", False),
    )
    inputs = StoreInputs("ten", NOW, {("host", "h"): "hs_1", ("runner", "r"): "rn_1"}, {("host", "h"): "hash"}, {})
    batch = records.compose(intentions, {}, inputs)
    assert [(entry.kind, entry.minted_id, entry.state) for entry in batch.entries] == [
        ("host", "hs_1", "pending"),
        ("runner", "rn_1", "pending"),
    ]
    assert [row.table for row in batch.rows] == ["hosts", "runner_registrations"]


def test_a_pending_reservation_keeps_its_id_and_anchors_relative_times() -> None:
    earlier = NOW - timedelta(minutes=30)
    pending = LedgerEntry("ten", "runner", "r", "hub", "rn_kept", None, "pending", earlier.isoformat())
    intentions = [Intention("runner", "r", "create", context={"record": runner(presence="online"), "id": "rn_kept"})]
    records = RunnersRecords()
    ledger = {("ten", "runner", "r", "hub"): pending}
    assert records.entropy(intentions, "ten", ledger) == (EntropyNeed("runner", "r", "", True),)
    batch = records.compose(intentions, ledger, StoreInputs("ten", NOW, {}, {("runner", "r"): "hash"}, {}))
    assert batch.entries[0] == pending
    assert registration(list(batch.rows))["last_seen_at"] == earlier
