"""Deterministic transcript expansion, independent of runner storage."""

from dataclasses import dataclass
from typing import Literal

from ..models.filler import Transcript
from .common import seeded_rng

_USER_TEXT = ("Please inspect the current work.", "Continue with the next step.", "Check the relevant details.")
_ASSISTANT_TEXT = (
    "I'll inspect the relevant files and report back.",
    "The current work is ready for the next step.",
    "I'll verify the details before proceeding.",
)
_TOOLS = ("read_file", "search", "run_tests")


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, str]


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    content: str


@dataclass(frozen=True)
class ExpandedTurn:
    role: Literal["user", "assistant"]
    text: str
    tool_call: ToolCall | None = None
    tool_result: ToolResult | None = None


@dataclass(frozen=True)
class ExpandedTranscript:
    turns: list[ExpandedTurn]
    finalized: bool


def generate_transcript(
    transcript: Transcript, *, seed: int = 1, prefix: str, key: str, field: str
) -> ExpandedTranscript:
    """Generate alternating turns with tool exchanges and append the authored tail."""
    rng = seeded_rng(seed, prefix, key, field)
    turns: list[ExpandedTurn] = []
    if transcript.generate is not None:
        spec = transcript.generate
        for i in range(spec.turns):
            if i % 2 == 0:
                turns.append(ExpandedTurn(role="user", text=rng.choice(_USER_TEXT)))
            else:
                call = None
                result = None
                if rng.random() < spec.tool_use:
                    name = rng.choice(_TOOLS)
                    call = ToolCall(id=f"call-{i}", name=name, arguments={"request": "inspect project"})
                    result = ToolResult(call_id=call.id, content=f"{name} completed successfully.")
                turns.append(
                    ExpandedTurn(role="assistant", text=rng.choice(_ASSISTANT_TEXT), tool_call=call, tool_result=result)
                )
    turns.extend(ExpandedTurn(role=turn.role, text=turn.text) for turn in transcript.then)
    return ExpandedTranscript(turns=turns, finalized=transcript.finalized)
