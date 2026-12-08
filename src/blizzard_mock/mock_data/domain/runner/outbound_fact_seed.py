"""Composes one runner-store ``outbound_buffer`` row — the panel's Facts section.

Mirrors the hub-bound fact kinds independently (no ``blizzard`` import), the same
precedent ``domain/ids.py`` sets. Each row lands unacked, as a fresh write does.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime

from blizzard_mock.mock_data.domain.facts import FactRow

# The one buffered kind a seed composes — mirrored from ``blizzard.foundation.fact_kinds``.
RUNNER_LOCALLY_PAUSED = "runner.locally_paused"


def compose_outbound_fact(
    *,
    kind: str,
    chunk_id: str | None,
    lease_id: str | None,
    payload: Mapping[str, object],
    created_at: datetime,
) -> FactRow:
    """One unacked ``outbound_buffer`` row."""
    return FactRow(
        table="outbound_buffer",
        values={
            "kind": kind,
            "chunk_id": chunk_id,
            "lease_id": lease_id,
            "payload": json.dumps(payload),
            "created_at": created_at,
            "acked_at": None,
        },
    )
