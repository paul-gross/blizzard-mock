"""Inputs for deterministic filler expansion."""

from typing import Literal, Self

from pydantic import Field, model_validator

from ..enums import EventSeverity
from .shared import Key, Model


class ParagraphSpec(Model):
    paragraphs: int = Field(default=1, ge=1)


class TextFiller(Model):
    generate: ParagraphSpec


Text = str | TextFiller


class ThreadFiller(Model):
    comments: int = Field(ge=0)
    authors: list[Key] = Field(min_length=1)


class UsageSpec(Model):
    every: str
    for_: str = Field(alias="for")
    models: list[str] = Field(min_length=1)
    cost_per_call: tuple[float, float]

    @model_validator(mode="after")
    def valid_cost(self) -> Self:
        if self.cost_per_call[0] < 0 or self.cost_per_call[0] > self.cost_per_call[1]:
            raise ValueError("cost_per_call must be an ordered nonnegative range")
        return self


class UsageFiller(Model):
    generate: UsageSpec


class EventFiller(Model):
    count: int = Field(ge=0)
    over: str
    severities: dict[EventSeverity, float]

    @model_validator(mode="after")
    def valid_weights(self) -> Self:
        if any(v < 0 for v in self.severities.values()) or abs(sum(self.severities.values()) - 1) > 1e-9:
            raise ValueError("severity weights must be nonnegative and sum to 1")
        return self


class Turn(Model):
    role: Literal["user", "assistant"]
    text: str


class TranscriptSpec(Model):
    turns: int = Field(ge=0)
    tool_use: float = Field(default=0.3, ge=0, le=1)
    #: How many generated assistant turns each spawn one subagent, from the first.
    subagents: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def subagents_fit(self) -> Self:
        if self.subagents > self.turns // 2:
            raise ValueError(f"subagents {self.subagents} exceeds the {self.turns // 2} generated assistant turns")
        return self


class Transcript(Model):
    generate: TranscriptSpec | None = None
    then: list[Turn] = Field(default_factory=list[Turn])
    finalized: bool = False
