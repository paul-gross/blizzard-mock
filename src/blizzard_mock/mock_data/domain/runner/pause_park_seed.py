"""Composes one runner-store ``pause_parks`` row, open (no ``pause_park_resumes`` sibling): the dormant shape of a
lease whose worker was interrupted by a pause."""

from __future__ import annotations

from datetime import datetime

from blizzard_mock.mock_data.domain.facts import FactRow


def compose_pause_park(*, lease_id: str, chunk_id: str, parked_at: datetime) -> FactRow:
    """One open operator-pause park."""
    return FactRow(
        table="pause_parks",
        values={"lease_id": lease_id, "chunk_id": chunk_id, "parked_at": parked_at},
    )
