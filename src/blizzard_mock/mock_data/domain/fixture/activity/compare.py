"""A held chunk against its declaration: every field the fixture declares, each difference under its field path.

A time the fixture declares relatively is not compared: it was fixed when the chunk was created. ``repositories`` has
nothing stored to compare with.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from ..application import Difference
from ..models import Chunk, Done, NeedsHuman, Paused, Stopped, WaitingOnHuman
from ..time import is_relative, resolve_fixture_instant
from .held import HeldChunk, derive_status


@dataclass(frozen=True)
class Declared:
    """A chunk as its fixture declares it, references resolved.

    ``graph``, ``project`` and ``urgency`` are ``None`` where neither the chunk nor its fixture's defaults name one.
    ``work`` holds each declared key with its ``(work source slug, ref)``, the ref ``None`` for a hub item, whose ref
    the hub minted, and ``""`` for an issue no apply has written.
    """

    chunk: Chunk
    graph: str | None
    project: str | None
    urgency: str | None
    work: Sequence[tuple[str, str, str | None]]
    usernames: Mapping[str, str]
    contents: Mapping[int, str]


class _Found:
    def __init__(self, key: str) -> None:
        self.key = key
        self.differences: list[Difference] = []

    def check(self, field: str, env: object, fixture: object) -> None:
        if env != fixture:
            self.differences.append(Difference("chunk", self.key, field, env, fixture))

    def time(self, field: str, env: datetime | None, fixture: str) -> None:
        if not is_relative(fixture) and (env is None or env != resolve_fixture_instant(fixture, env)):
            self.differences.append(
                Difference("chunk", self.key, field, None if env is None else env.isoformat(), fixture)
            )


def _work(found: _Found, declared: Declared, held: HeldChunk) -> None:
    matches = len(declared.work) == len(held.work) and all(
        any(source == other and (ref is None or ref == number) for other, number in held.work)
        for _, source, ref in declared.work
    )
    if not matches:
        found.check("work", [f"{source}#{ref}" for source, ref in held.work], [key for key, _, _ in declared.work])


def _moves(found: _Found, chunk: Chunk, held: HeldChunk) -> None:
    if chunk.node is not None:
        node = held.done_from if isinstance(chunk, Done) and held.terminal else held.node
        found.check("node", node, chunk.node)
    if not chunk.history:
        return
    expected = [step.node for step in chunk.history] + ([] if chunk.node is None else [chunk.node])
    if list(held.path) != expected:
        found.check("history", list(held.path), expected)
        return
    for index, step in enumerate(chunk.history):
        if step.choice is not None:
            found.check(f"history.{index}.choice", held.choices[index], step.choice)
        found.time(f"history.{index}.at", held.entered[index], step.at)


def _artifacts(found: _Found, declared: Declared, held: HeldChunk) -> None:
    for index, artifact in enumerate(declared.chunk.artifacts):
        contents = [item.content for item in held.artifacts if (item.name, item.node) == (artifact.name, artifact.node)]
        if not contents:
            found.check(f"artifacts.{index}", None, f"{artifact.name} at {artifact.node}")
        elif declared.contents[index] not in contents:
            found.check(f"artifacts.{index}.content", contents[-1], declared.contents[index])


def _questions(found: _Found, chunk: WaitingOnHuman, declared: Declared, held: HeldChunk) -> None:
    if len(held.questions) != len(chunk.questions):
        found.check("questions", len(held.questions), len(chunk.questions))
        return
    by_text = {question.text: question for question in held.questions}
    for index, question in enumerate(chunk.questions):
        path = f"questions.{index}"
        other = by_text.get(question.text)
        if other is None:
            found.check(f"{path}.text", None, question.text)
            continue
        found.check(f"{path}.options", list(other.options), list(question.options))
        found.time(f"{path}.at", other.at, question.at)
        answer = question.answer
        if answer is None or other.answer is None:
            found.check(
                f"{path}.answer",
                None if other.answer is None else other.answer.text,
                None if answer is None else answer.text,
            )
            continue
        found.check(f"{path}.answer.text", other.answer.text, answer.text)
        found.check(f"{path}.answer.by", other.answer.by, declared.usernames[answer.by])
        found.time(f"{path}.answer.at", other.answer.at, answer.at)


def _status_facts(found: _Found, declared: Declared, held: HeldChunk) -> None:
    chunk = declared.chunk
    if isinstance(chunk, Paused) and held.pause is not None:
        found.check("paused.by", held.pause[0], declared.usernames[chunk.paused.by])
        found.time("paused.at", held.pause[1], chunk.paused.at)
    elif isinstance(chunk, Stopped) and held.stop is not None:
        found.check("stopped.by", held.stop[0], declared.usernames[chunk.stopped.by])
        found.time("stopped.at", held.stop[1], chunk.stopped.at)
    elif isinstance(chunk, NeedsHuman) and held.escalation is not None:
        cause, detail, at = held.escalation
        found.check("escalation.cause", cause, chunk.escalation.cause)
        if chunk.escalation.detail is not None:
            found.check("escalation.detail", detail, chunk.escalation.detail)
        found.time("escalation.at", at, chunk.escalation.at)
    elif isinstance(chunk, WaitingOnHuman):
        if chunk.decision is None:
            _questions(found, chunk, declared, held)
        elif not held.decided:
            found.check("decision", None, "a decision")
        else:
            found.check("decision.imposed_by", held.imposer, chunk.decision.imposed_by)


def differences(declared: Declared, held: HeldChunk) -> list[Difference]:
    chunk = declared.chunk
    found = _Found(chunk.key)
    status = derive_status(held)
    found.check("status", status, chunk.status)
    for field, env, fixture in (
        ("graph", held.graph, declared.graph),
        ("project", held.project, declared.project),
        ("urgency", held.urgency, declared.urgency),
    ):
        if fixture is not None:
            found.check(field, env, fixture)
    _moves(found, chunk, held)
    if chunk.runner is not None:
        found.check("runner", held.runner, chunk.runner)
    _work(found, declared, held)
    if chunk.after:
        found.check("after", sorted(held.after), sorted(chunk.after))
    _artifacts(found, declared, held)
    if status == chunk.status:
        _status_facts(found, declared, held)
    return found.differences
