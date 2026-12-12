"""Capability-matched queue selection — the mock's own reimplementation of
``blizzard.hub.domain.execution.eligibility.EligibilityCheck`` and
``blizzard.hub.domain.operations.queue.select_matched_entry``, over the
mock's flat ``ChunkState``/``NodeSpec`` graph shape rather than the real hub's ``Graph``/``Node``.

The mock's seed vocabulary already IS a graph: a ``NodeSpec``'s ``choices[].to`` are its
outbound edges, walked directly below rather than through a separate edge-lookup seam."""

from __future__ import annotations

from collections.abc import Sequence
from enum import Enum
from fnmatch import fnmatchcase

from blizzard_mock.mock_hub.domain.models import TERMINAL, ChunkState, Executor, NodeSpec
from blizzard_mock.mock_hub.domain.state import RunnerCapability


class QueueMatchPolicy(Enum):
    """The matched fleet peek's hold-or-pass-over policy — applied to the
    capability-eligibility and blocked-dependency dimensions together, never one alone.
    :meth:`of` never raises: an unrecognized wire value reads as :attr:`PASS_OVER`,
    mirroring ``blizzard.hub.domain.operations.queue.queue_match_policy``, the hub's rule over
    ``blizzard.foundation.queue_policy.QueueMatchPolicy``."""

    HOLD = "hold"
    PASS_OVER = "pass-over"

    @classmethod
    def of(cls, value: str) -> QueueMatchPolicy:
        return cls.HOLD if value == cls.HOLD.value else cls.PASS_OVER


def _reachable_runner_node_ids(chunk: ChunkState, start: str) -> list[str]:
    """Every runner-owned node reached from ``start``, DFS over each node's own
    ``choices[].to`` edges, visiting each node id at most once (cycle-safe) — the mock's
    own mirror of ``EligibilityCheck._reachable_runner_nodes``. A hub node is traversed
    through but contributes nothing itself."""
    seen: set[str] = set()
    runner_ids: list[str] = []
    stack = [start]
    while stack:
        node_id = stack.pop()
        if node_id in seen:
            continue
        seen.add(node_id)
        node = chunk.node(node_id)
        if node is None:
            continue
        if node.executor is Executor.RUNNER and node.mode != "shell":
            runner_ids.append(node_id)
        for choice in node.choices:
            if choice.to != TERMINAL:
                stack.append(choice.to)
    return runner_ids


def effective_harnesses(node: NodeSpec, chunk: ChunkState) -> list[str]:
    """A node's own declared harnesses, else the chunk's default — the mock's own stand-in
    for ``EffectiveSession.of``'s declaration-over-chunk-default merge; the mock's flat
    ``NodeSpec`` carries no separate named-session-declaration registry to resolve
    through, so the node's own ``session_harnesses`` stands in for a declaration."""
    return list(node.session_harnesses) if node.session_harnesses else list(chunk.default_harnesses)


def effective_model(node: NodeSpec, chunk: ChunkState) -> list[str]:
    """The ``effective_harnesses`` counterpart for the strict tier check's model
    preference."""
    return list(node.session_model) if node.session_model else list(chunk.default_model)


def _supported(entry: str, capability: RunnerCapability) -> bool:
    """Whether the native name ``entry`` matches a pattern the capability reported — an import-free copy of
    ``blizzard.foundation.model_support.model_supported``: case-sensitive, ``*`` crosses ``/``, and a
    ``blizzard:`` tier never matches."""
    return not entry.startswith("blizzard:") and any(
        fnmatchcase(entry, pattern) for pattern in capability.supported_models
    )


def _lineage_satisfied(chunk: ChunkState, node_id: str, capabilities: Sequence[RunnerCapability]) -> bool:
    """Whether some reported capability could serve ``node_id``'s effective session —
    the mock's own mirror of ``EligibilityCheck._lineage_satisfied``. A capability health
    has withdrawn from selection satisfies no lineage, mirroring the real
    hub's own filter."""
    node = chunk.node(node_id)
    if node is None:
        return True  # unreachable defensively — an unseeded node id was never walked to
    available = [capability for capability in capabilities if capability.available]
    harnesses = effective_harnesses(node, chunk)
    if not harnesses:
        return any(capability.default for capability in available)
    model = effective_model(node, chunk)
    strict = bool(model) and (len(harnesses) > 1 or any(entry.startswith("blizzard:") for entry in model))
    for harness_id in harnesses:
        capability = next((c for c in available if c.harness_id == harness_id), None)
        if capability is None:
            continue
        if strict and not any(entry in capability.tiers or _supported(entry, capability) for entry in model):
            continue
        return True
    return False


def capability_ineligible(
    chunk: ChunkState, node_id: str, capabilities: Sequence[RunnerCapability], *, shell_checks: bool = False
) -> bool:
    """Whether ``capabilities`` cannot work ``chunk`` from ``node_id`` — the mock's own
    mirror of ``blizzard.hub.domain.operations.queue._capability_ineligible``. Asserting no
    capabilities is valid only for opted-in shell work without reachable agents."""
    if not shell_checks and chunk.has_shell:
        return True
    if not capabilities and not chunk.has_shell:
        return True
    return not all(
        _lineage_satisfied(chunk, node_id, capabilities) for node_id in _reachable_runner_node_ids(chunk, node_id)
    )
