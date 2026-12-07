import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

from blizzard_mock.mock_data.domain.fixture.enums import EVENT_LOG_SEVERITY
from blizzard_mock.mock_data.domain.fixture.fillers.events import EVENT_PHRASES, generate_events
from blizzard_mock.mock_data.domain.fixture.fillers.usage import generate_usage
from blizzard_mock.mock_data.domain.fixture.models.filler import EventFiller, UsageFiller
from blizzard_mock.mock_data.domain.hub.event_seed import HUB_EVENT_KINDS, PROJECTED_EVENT_KINDS

INSTANT = datetime(2025, 1, 1, tzinfo=UTC)


def test_usage_shape_and_seed() -> None:
    filler = UsageFiller.model_validate(
        {"generate": {"every": "1h", "for": "7d", "models": ["a", "b"], "cost_per_call": [0.02, 0.4]}}
    )
    rows = generate_usage(filler, INSTANT, "node", key="chunk")
    assert len(rows) == 168
    assert rows[0].at == INSTANT - timedelta(hours=167)
    assert rows[-1].at == INSTANT
    assert rows[0].kind == "spawn" and all(r.kind == "resume" for r in rows[1:])
    assert [r.model for r in rows[:3]] == ["a", "b", "a"]
    assert all(
        20_000 <= r.input_tokens <= 200_000 and 1_000 <= r.output_tokens <= 20_000 and 0.02 <= r.cost_usd <= 0.4
        for r in rows
    )
    assert rows == generate_usage(filler, INSTANT, "node", key="chunk")
    assert rows == generate_usage(filler, INSTANT, "node", key="chunk", seed=1)
    assert rows != generate_usage(filler, INSTANT, "node", key="chunk", seed=2)


def test_events_shape() -> None:
    filler = EventFiller.model_validate(
        {"count": 30, "over": "2d", "severities": {"info": 0.6, "warning": 0.3, "critical": 0.1}}
    )
    rows = generate_events(filler, INSTANT, key="activity", prefix="p-")
    assert len(rows) == 30
    assert rows[0].key == "p-activity#generated-1"
    assert all(
        INSTANT - timedelta(days=2) <= r.at <= INSTANT
        and EVENT_LOG_SEVERITY[r.kind] == r.severity
        and r.message == EVENT_PHRASES[r.kind]
        and r.chunk is None
        and r.runner is None
        for r in rows
    )
    assert rows == generate_events(filler, INSTANT, key="activity", prefix="p-")
    assert rows == generate_events(filler, INSTANT, key="activity", prefix="p-", seed=1)
    assert rows != generate_events(filler, INSTANT, key="activity", prefix="p-", seed=2)


def test_event_severity_weights_determine_selection() -> None:
    for selected in ("info", "warning", "critical"):
        filler = EventFiller.model_validate(
            {
                "count": 30,
                "over": "2d",
                "severities": {severity: float(severity == selected) for severity in ("info", "warning", "critical")},
            }
        )
        rows = generate_events(filler, INSTANT, key="activity")
        assert len(rows) == 30
        assert {row.severity for row in rows} == {selected}


def test_no_generated_event_is_a_hub_level_or_projected_kind_at_any_severity() -> None:
    for selected in ("info", "warning", "critical"):
        filler = EventFiller.model_validate(
            {
                "count": 200,
                "over": "2d",
                "severities": {severity: float(severity == selected) for severity in ("info", "warning", "critical")},
            }
        )
        kinds = {row.kind for row in generate_events(filler, INSTANT, key="activity")}
        assert kinds and not kinds & (HUB_EVENT_KINDS | PROJECTED_EVENT_KINDS)


def test_generated_outputs_are_stable_across_processes() -> None:
    code = """
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from blizzard_mock.mock_data.domain.fixture.fillers.text import generate_text
from blizzard_mock.mock_data.domain.fixture.fillers.thread import generate_thread
from blizzard_mock.mock_data.domain.fixture.fillers.transcript import generate_transcript
from blizzard_mock.mock_data.domain.fixture.fillers.usage import generate_usage
from blizzard_mock.mock_data.domain.fixture.fillers.events import generate_events
from blizzard_mock.mock_data.domain.fixture.models.filler import (
    TextFiller, ThreadFiller, Transcript, UsageFiller, EventFiller,
)
now = datetime(2025, 1, 1, tzinfo=UTC)
args = dict(prefix="p-", key="fixture", field="field")
results = {
    "text": generate_text(TextFiller.model_validate({"generate": {"paragraphs": 2}}), **args),
    "thread": [asdict(x) for x in generate_thread(
        ThreadFiller.model_validate({"comments": 4, "authors": ["a", "b"]}),
        issue_at=now - timedelta(days=1), instant=now, **args)],
    "transcript": asdict(generate_transcript(
        Transcript.model_validate({"generate": {"turns": 10, "tool_use": 0.5},
                                   "then": [{"role": "assistant", "text": "Done."}]}), **args)),
    "usage": [asdict(x) for x in generate_usage(
        UsageFiller.model_validate({"generate": {"every": "1h", "for": "7d",
            "models": ["a", "b"], "cost_per_call": [0.02, 0.4]}}), now, "node", **args)],
    "events": [asdict(x) for x in generate_events(
        EventFiller.model_validate({"count": 30, "over": "2d",
            "severities": {"info": 0.6, "warning": 0.3, "critical": 0.1}}), now, **args)],
}
print(json.dumps(results, sort_keys=True, separators=(",", ":"), default=lambda x: x.isoformat()))
"""
    outputs = [
        subprocess.check_output([sys.executable, "-c", code], env={**os.environ, "PYTHONHASHSEED": value}, text=True)
        for value in ("1", "123")
    ]
    assert outputs[0] == outputs[1]
