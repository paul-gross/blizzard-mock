"""Pure fixture fact composition."""

from datetime import UTC, datetime

import pytest

from blizzard_mock.mock_data.domain.fixture.application import Intention
from blizzard_mock.mock_data.domain.fixture.garden_records import GardenRecords
from blizzard_mock.mock_data.domain.fixture.persistence import EntropyNeed, LedgerEntry, StoreInputs
from blizzard_mock.mock_data.domain.fixture.records import compose_store_batch, entropy_requests
from blizzard_mock.mock_data.domain.fixture.shell_records import ShellRecords

CONTRIBUTORS = (ShellRecords(), GardenRecords())


def test_pending_invitation_uses_reserved_apply_instant_for_expiry() -> None:
    item = Intention(
        "invitation",
        "key",
        "create",
        {
            "email": "x@example.com",
            "role": "guest",
            "at": "2020-01-01T00:00:00Z",
            "expires": "+7d",
        },
    )
    pending = LedgerEntry(
        "tenant", "invitation", "key", "hub", "reserved", None, "pending", "2026-01-01T00:00:00+00:00"
    )
    batch = compose_store_batch(
        CONTRIBUTORS,
        [item],
        {("tenant", "invitation", "key", "hub"): pending},
        StoreInputs("tenant", datetime(2026, 2, 1, tzinfo=UTC), {}, {("invitation", "key"): "hash"}, {}),
    )
    assert batch.entries == [pending]
    assert batch.rows[0].values["created_at"] == datetime(2020, 1, 1, tzinfo=UTC)
    assert batch.rows[0].values["expires_at"] == datetime(2026, 1, 8, tzinfo=UTC)


def test_unchanged_person_with_missing_membership_is_repaired() -> None:
    item = Intention("person", "alice", "unchanged", {"role": "admin"}, {"id": "usr1", "membership_missing": True})
    assert not entropy_requests(CONTRIBUTORS, [item], "tenant", {})
    batch = compose_store_batch(
        CONTRIBUTORS, [item], {}, StoreInputs("tenant", datetime(2026, 1, 1, tzinfo=UTC), {}, {}, {})
    )
    assert [row.table for row in batch.rows] == ["membership_facts"]
    assert batch.rows[0].values["user_id"] == "usr1"


@pytest.mark.parametrize(
    "kind,outcome", [(None, None), ("passed", None), ("accepted", "minted"), ("accepted", "declined")]
)
def test_proposal_composition_and_pending_recovery(kind: str | None, outcome: str | None) -> None:
    closure = None if kind is None else {"kind": kind, "item_outcome": outcome, "by": "alice", "at": "-1d"}
    item = Intention(
        "proposal",
        "p",
        "create",
        {"routine": "routine", "class": "quality", "at": "-2d", "title": "Title", "body": "Body", "closure": closure},
        {"project_id": "project-id", "closure_actor_id": "usr-id"},
    )
    assert entropy_requests(CONTRIBUTORS, [item], "tenant", {}) == (EntropyNeed("proposal", "p", "gprop", False),)
    pending = LedgerEntry(
        "tenant", "proposal", "p", "hub", "gprop_reserved", None, "pending", "2026-01-03T00:00:00+00:00"
    )
    ledger = {("tenant", "proposal", "p", "hub"): pending}
    assert entropy_requests(CONTRIBUTORS, [item], "tenant", ledger) == ()
    batch = compose_store_batch(
        CONTRIBUTORS, [item], ledger, StoreInputs("tenant", datetime(2026, 2, 1, tzinfo=UTC), {}, {}, {})
    )
    assert batch.entries == [pending]
    proposal = batch.rows[0].values
    assert proposal == {
        "proposal_id": "gprop_reserved",
        "tenant_id": "tenant",
        "project_id": "project-id",
        "origin": "routine-run",
        "routine_name": "routine",
        "created_by": None,
        "class": "quality",
        "title": "Title",
        "body": "Body",
        "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "source_artifact_id": None,
        "ref": None,
    }
    assert len(batch.rows) == (1 if kind is None else 2)
    if kind is not None:
        closed = batch.rows[1].values
        assert closed["tenant_id"] == "tenant"
        assert closed["closed_by"] == "usr-id"
        assert closed["closed_at"] == datetime(2026, 1, 2, tzinfo=UTC)
        assert closed["closure"] == kind
        assert closed["item_outcome"] == outcome
        assert closed["source"] == ("hub" if outcome == "minted" else None)
        assert closed["ref"] == ("gprop_reserved" if outcome == "minted" else None)


def test_proposal_unchanged_and_unreconciled_do_not_write() -> None:
    items = [Intention("proposal", action, action, {}) for action in ("unchanged", "unreconciled")]
    assert entropy_requests(CONTRIBUTORS, items, "tenant", {}) == ()
    batch = compose_store_batch(
        CONTRIBUTORS, items, {}, StoreInputs("tenant", datetime(2026, 1, 1, tzinfo=UTC), {}, {}, {})
    )
    assert batch.rows == []
    assert batch.entries == []
