"""Pure fixture fact composition."""

from datetime import UTC, datetime

from blizzard_mock.mock_data.domain.fixture.application import Intention
from blizzard_mock.mock_data.domain.fixture.persistence import LedgerEntry
from blizzard_mock.mock_data.domain.fixture.records import compose_store_batch, entropy_requests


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
        [item],
        {("tenant", "invitation", "key", "hub"): pending},
        "tenant",
        datetime(2026, 2, 1, tzinfo=UTC),
        {},
        {("invitation", "key"): "hash"},
    )
    assert batch.entries == [pending]
    assert batch.rows[0].values["created_at"] == datetime(2020, 1, 1, tzinfo=UTC)
    assert batch.rows[0].values["expires_at"] == datetime(2026, 1, 8, tzinfo=UTC)


def test_unchanged_person_with_missing_membership_is_repaired() -> None:
    item = Intention("person", "alice", "unchanged", {"role": "admin"}, {"id": "usr1", "membership_missing": True})
    assert not entropy_requests([item], "tenant", {})
    batch = compose_store_batch([item], {}, "tenant", datetime(2026, 1, 1, tzinfo=UTC), {}, {})
    assert [row.table for row in batch.rows] == ["membership_facts"]
    assert batch.rows[0].values["user_id"] == "usr1"
