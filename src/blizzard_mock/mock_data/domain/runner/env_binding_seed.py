"""Composes one runner-store ``env_bindings`` row — the panel's Environments section.

Never composed bare: ``scenario_seed`` and the fixture mirror compose one alongside every mirrored lease.
"""

from __future__ import annotations

from datetime import datetime

from blizzard_mock.mock_data.domain.facts import FactRow


def compose_env_binding(*, chunk_id: str, environment_id: str, workdir: str, bound_at: datetime) -> FactRow:
    """One held ``env_bindings`` row — no ``binding_releases`` composed, so it reads
    as held (``HELD_BINDING``, ``sqlalchemy_store.py``)."""
    return FactRow(
        table="env_bindings",
        values={"chunk_id": chunk_id, "environment_id": environment_id, "workdir": workdir, "bound_at": bound_at},
    )


def compose_binding_release(
    *, chunk_id: str, environment_id: str, released_at: datetime, lease_epoch_floor: int
) -> FactRow:
    """One ``binding_releases`` row, closing the binding written before it: the later ``seq`` releases."""
    return FactRow(
        table="binding_releases",
        values={
            "chunk_id": chunk_id,
            "environment_id": environment_id,
            "released_at": released_at,
            "lease_epoch_floor": lease_epoch_floor,
        },
    )
