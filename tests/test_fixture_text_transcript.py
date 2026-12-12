"""Generated prose, threads, and transcripts retain their specified shape."""

from datetime import UTC, datetime, timedelta
from typing import TypedDict

import pytest
from pydantic import ValidationError

from blizzard_mock.mock_data.domain.fixture.fillers.text import generate_text
from blizzard_mock.mock_data.domain.fixture.fillers.thread import generate_thread
from blizzard_mock.mock_data.domain.fixture.fillers.transcript import generate_transcript
from blizzard_mock.mock_data.domain.fixture.models.filler import (
    ParagraphSpec,
    TextFiller,
    ThreadFiller,
    Transcript,
    TranscriptSpec,
    Turn,
)


class GenerationInput(TypedDict):
    seed: int
    prefix: str
    key: str
    field: str


_INPUT: GenerationInput = {"seed": 1, "prefix": "demo", "key": "task", "field": "body"}


def test_text_shape_and_literal() -> None:
    spec = TextFiller(generate=ParagraphSpec(paragraphs=4))
    text = generate_text(spec, **_INPUT)
    assert text == generate_text(spec, **_INPUT)
    assert text == generate_text(spec, prefix="demo", key="task", field="body")
    assert text != generate_text(spec, seed=2, prefix="demo", key="task", field="body")
    assert all(2 <= len(paragraph.split(". ")) <= 5 for paragraph in text.split("\n\n"))
    assert generate_text("authored", **_INPUT) == "authored"


@pytest.mark.parametrize("paragraphs", [1, 4])
def test_text_respects_requested_paragraph_count(paragraphs: int) -> None:
    text = generate_text(TextFiller(generate=ParagraphSpec(paragraphs=paragraphs)), **_INPUT)
    assert len(text.split("\n\n")) == paragraphs


def test_thread_spacing_and_authors() -> None:
    instant = datetime(2026, 1, 2, tzinfo=UTC)
    issue_at = instant - timedelta(days=1)
    spec = ThreadFiller(comments=3, authors=["lee", "sam"])
    comments = generate_thread(spec, issue_at=issue_at, instant=instant, **_INPUT)
    assert [c.author for c in comments] == ["lee", "sam", "lee"]
    assert [c.at for c in comments] == [issue_at + timedelta(hours=h) for h in (6, 12, 18)]
    assert comments == generate_thread(spec, issue_at=issue_at, instant=instant, **_INPUT)
    assert comments == generate_thread(
        spec, issue_at=issue_at, instant=instant, prefix="demo", key="task", field="body"
    )
    other = generate_thread(spec, issue_at=issue_at, instant=instant, seed=2, prefix="demo", key="task", field="body")
    assert [comment.body for comment in comments] != [comment.body for comment in other]
    assert [(comment.author, comment.at) for comment in comments] == [(comment.author, comment.at) for comment in other]
    assert (
        generate_thread(ThreadFiller(comments=0, authors=["lee"]), issue_at=issue_at, instant=instant, **_INPUT) == []
    )


def test_transcript_tool_exchanges_and_tail() -> None:
    spec = Transcript(
        generate=TranscriptSpec(turns=6, tool_use=1),
        then=[Turn(role="assistant", text="Done.")],
        finalized=True,
    )
    result = generate_transcript(spec, **_INPUT)
    assert result == generate_transcript(spec, **_INPUT)
    assert result == generate_transcript(spec, prefix="demo", key="task", field="body")
    other = generate_transcript(spec, seed=2, prefix="demo", key="task", field="body")
    assert result.turns[:-1] != other.turns[:-1]
    assert [turn.role for turn in result.turns] == [turn.role for turn in other.turns]
    assert result.turns[-1] == other.turns[-1]
    assert result.finalized
    assert [turn.role for turn in result.turns] == ["user", "assistant"] * 3 + ["assistant"]
    assert result.turns[-1].text == "Done."
    for turn in result.turns[1:6:2]:
        assert turn.tool_call is not None
        assert turn.tool_result is not None
        assert turn.tool_call.id == turn.tool_result.call_id
    assert all(turn.tool_call is None for turn in result.turns[::2])


def test_transcript_without_generated_turns() -> None:
    result = generate_transcript(Transcript(then=[Turn(role="user", text="Hello")]), **_INPUT)
    assert len(result.turns) == 1
    assert result.turns[0].text == "Hello"


def test_the_first_assistant_turns_each_spawn_a_subagent_through_an_agent_call() -> None:
    spec = Transcript(generate=TranscriptSpec(turns=6, tool_use=0, subagents=2))
    result = generate_transcript(spec, **_INPUT)
    assert result == generate_transcript(spec, **_INPUT)
    spawning = [turn for turn in result.turns if turn.subagent is not None]
    assert spawning == result.turns[1:4:2]
    for turn in spawning:
        assert turn.tool_call is not None and turn.tool_result is not None and turn.subagent is not None
        assert turn.tool_call.name == "Agent"
        assert set(turn.tool_call.arguments) == {"subagent_type", "description", "prompt"}
        assert turn.tool_call.arguments["subagent_type"] == turn.subagent.agent_type
        assert [sub.role for sub in turn.subagent.turns] == ["user", "assistant"]
        assert turn.subagent.turns[0].text == turn.tool_call.arguments["prompt"]
    assert result.turns[5].tool_call is None


def test_more_subagents_than_generated_assistant_turns_is_refused() -> None:
    assert TranscriptSpec(turns=3, subagents=1).subagents == 1
    with pytest.raises(ValidationError, match="subagents 2 exceeds the 1 generated assistant turns"):
        TranscriptSpec(turns=3, subagents=2)
