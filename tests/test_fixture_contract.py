"""Fixture vocabularies must track the sibling's authoritative contracts."""

import json
import os
import subprocess
from pathlib import Path
from typing import Any, get_args

import pytest

from blizzard_mock.mock_data.domain.fixture import enums
from blizzard_mock.mock_data.domain.hub.chunk_seed import ESCALATION_CAUSES, STATUSES
from blizzard_mock.mock_data.domain.runner.lease_seed import PUBLISHED_REASONS
from blizzard_mock.mock_data.domain.runner.outbound_fact_seed import RUNNER_LOCALLY_PAUSED

pytestmark = pytest.mark.needs_blizzard

_BLIZZARD = Path(os.environ.get("BLIZZARD_SOURCE") or Path(__file__).resolve().parents[2] / "blizzard")
_DRIVER = """
import enum, importlib, json, typing
symbols = {
    "Status": "blizzard.foundation.chunk_status:ChunkStatus",
    "EscalationCause": "blizzard.foundation.escalation_causes:EscalationCause",
    "Lever": "blizzard.foundation.declared_lever:DeclaredLever",
    "ClosureKind": "blizzard.foundation.garden_proposals:GardenProposalClosureKind",
    "ItemOutcome": "blizzard.foundation.garden_proposals:GardenProposalItemOutcome",
    "Role": "blizzard.auth_core:Role",
    "MissReason": "blizzard.foundation.subscription_miss:SampleMissReason",
    "Priority": "blizzard.foundation.work_items:WorkItemPriority",
    "LandingPolicy": "blizzard.foundation.landing_policy:LandingPolicy",
    "UsageKind": "blizzard.foundation.usage_kind:UsageKind",
    "VersionRefusal": "blizzard.foundation.runner_version:VersionRefusalReason",
    "EventKind": "blizzard.foundation.event_log:EventLogKind",
    "EventSeverity": "blizzard.foundation.event_log:EventLogSeverity",
    "LeaseClosureReason": "blizzard.foundation.leases:LeaseClosureReason",
}
result = {}
for name, path in symbols.items():
    module, symbol = path.split(":")
    value = getattr(importlib.import_module(module), symbol)
    if isinstance(value, type) and issubclass(value, enum.Enum):
        result[name] = [member.value for member in value]
    else:
        result[name] = list(typing.get_args(getattr(value, "__value__", value)))
from blizzard.foundation.event_log import EVENT_LOG_SEVERITY
result["severity_map"] = {key: value.value for key, value in EVENT_LOG_SEVERITY.items()}
from blizzard.foundation.fact_kinds import RUNNER_LOCALLY_PAUSED
result["paused_report"] = RUNNER_LOCALLY_PAUSED
print(json.dumps(result))
"""


def _authoritative() -> dict[str, Any]:
    python = _BLIZZARD.resolve() / ".venv" / "bin" / "python"
    assert python.is_file(), f"no sibling blizzard interpreter at {python}; parity is unverifiable"
    result = subprocess.run([str(python), "-c", _DRIVER], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _assert_parity(real: dict[str, Any]) -> None:
    for name in (
        "Status",
        "EscalationCause",
        "Lever",
        "ClosureKind",
        "ItemOutcome",
        "MissReason",
        "Priority",
        "LandingPolicy",
        "UsageKind",
        "VersionRefusal",
        "EventKind",
        "EventSeverity",
    ):
        assert set(get_args(getattr(enums, name))) == set(real[name]), f"{name} vocabulary differs"
    assert set(get_args(enums.Role)) == {"guest", "contributor", "admin"}
    assert set(get_args(enums.Role)) <= set(real["Role"])
    assert set(STATUSES) == set(real["Status"])
    assert set(ESCALATION_CAUSES) == set(real["EscalationCause"])
    assert real["severity_map"] == enums.EVENT_LOG_SEVERITY


def test_vocabulary_contract() -> None:
    _assert_parity(_authoritative())


def test_guard_detects_divergence() -> None:
    real = _authoritative()
    real["UsageKind"] = [*real["UsageKind"], "future"]
    with pytest.raises(AssertionError, match="UsageKind vocabulary differs"):
        _assert_parity(real)


def test_the_brakes_report_is_the_fact_kind_the_runner_reports_its_pause_as() -> None:
    assert _authoritative()["paused_report"] == RUNNER_LOCALLY_PAUSED


def test_the_closure_reasons_a_mirror_writes_are_the_runners_published_ones() -> None:
    assert sorted(PUBLISHED_REASONS) == sorted(_authoritative()["LeaseClosureReason"])
