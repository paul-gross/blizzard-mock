"""A held chunk against its declaration: every field the fixture declares, each difference under its field path.

A time the fixture declares relatively is not compared: it was fixed when the chunk was created. ``repositories`` has
nothing stored to compare with.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from ...hub.artifact_seed import GIT_COMMIT
from ..application import Difference
from ..models import Chunk, Claimed, Done, NeedsHuman, Paused, Question, Running, Stopped, WaitingOnHuman
from ..time import is_relative, resolve_fixture_instant
from .held import HeldArtifact, HeldChunk, HeldQuestion, derive_status
from .usage_events.usage import PlannedUsage, usage_differences


@dataclass(frozen=True)
class Declared:
    """A chunk as its fixture declares it, references resolved.

    ``graph``, ``project`` and ``urgency`` are ``None`` where neither the chunk nor its fixture's defaults name one.
    ``work`` holds each declared key with its ``(work source slug, ref)``, the ref ``None`` for a hub item, whose ref
    the hub minted, and ``""``, which nothing holds, for an issue no apply has written or a hub item the hub minted
    another chunk for.
    """

    chunk: Chunk
    graph: str | None
    project: str | None
    urgency: str | None
    work: Sequence[tuple[str, str, str | None]]
    usernames: Mapping[str, str]
    contents: Mapping[int, str]
    usage: Sequence[PlannedUsage] = ()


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
        if "history" in chunk.model_fields_set and len(held.path) > 1:
            found.check("history", list(held.path), [])
        return
    expected = [step.node for step in chunk.history] + ([] if chunk.node is None else [chunk.node])
    if list(held.path) != expected:
        found.check("history", list(held.path), expected)
        return
    for index, step in enumerate(chunk.history):
        if step.choice is not None:
            found.check(f"history.{index}.choice", held.choices[index], step.choice)
        found.time(f"history.{index}.at", held.entered[index], step.at)


def _added(item: HeldArtifact) -> bool:
    """Whether a held artifact is one the hub's polling or the apply writes beside the declared ones: a commit
    pointer, or an asset at a hub node."""
    return item.kind == GIT_COMMIT or item.hub


def _artifacts(found: _Found, declared: Declared, held: HeldChunk) -> None:
    """Give each declared artifact a held one of its name, node, kind and content (a commit's branch), then report the
    declarations left over and any held artifact neither declared nor added beside them."""
    chunk = declared.chunk

    def shape(item: HeldArtifact) -> tuple[str, str, str, str]:
        return item.name, item.node, item.kind, item.content

    def content(index: int) -> str:
        artifact = chunk.artifacts[index]
        return str(artifact.branch) if artifact.kind == GIT_COMMIT else declared.contents[index]

    spare = list(held.artifacts)
    unpaired: list[int] = []
    for index, artifact in enumerate(chunk.artifacts):
        wanted = (artifact.name, artifact.node, artifact.kind, content(index))
        match = next((item for item in spare if shape(item) == wanted), None)
        if match is not None:
            spare.remove(match)
        else:
            unpaired.append(index)
    for index in unpaired:
        artifact = chunk.artifacts[index]
        named = (artifact.name, artifact.node, artifact.kind)
        other = next((item for item in spare if shape(item)[:3] == named), None)
        if other is not None:
            spare.remove(other)
            field = "branch" if artifact.kind == GIT_COMMIT else "content"
            found.check(f"artifacts.{index}.{field}", other.content, content(index))
        else:
            found.check(f"artifacts.{index}", None, f"{artifact.name} at {artifact.node}")
    if "artifacts" in chunk.model_fields_set and not unpaired and any(not _added(item) for item in spare):
        found.check(
            "artifacts",
            [f"{item.name} at {item.node}" for item in held.artifacts if not _added(item)],
            [f"{item.name} at {item.node}" for item in chunk.artifacts],
        )


def _bounces(found: _Found, chunk: Chunk, held: HeldChunk) -> None:
    """Compare the declared bounces by cause, and those declared at an absolute time by it too."""
    if "bounces" not in chunk.model_fields_set:
        return
    causes = sorted(cause for cause, _ in held.bounces)
    if causes != sorted(bounce.cause for bounce in chunk.bounces):
        found.check("bounces", [cause for cause, _ in held.bounces], [bounce.cause for bounce in chunk.bounces])
        return
    spare = list(held.bounces)
    for index, bounce in enumerate(chunk.bounces):
        if is_relative(bounce.at):
            continue
        at = resolve_fixture_instant(bounce.at, spare[0][1] if spare else held.bounces[0][1])
        if (bounce.cause, at) in spare:
            spare.remove((bounce.cause, at))
            continue
        other = next((stamp for cause, stamp in spare if cause == bounce.cause), None)
        found.time(f"bounces.{index}.at", other, bounce.at)


def _question(
    key: str, index: int, question: Question, other: HeldQuestion, usernames: Mapping[str, str]
) -> list[Difference]:
    found = _Found(key)
    path = f"questions.{index}"
    found.check(f"{path}.options", list(other.options), list(question.options))
    found.time(f"{path}.at", other.at, question.at)
    answer = question.answer
    if answer is None or other.answer is None:
        found.check(
            f"{path}.answer",
            None if other.answer is None else other.answer.text,
            None if answer is None else answer.text,
        )
        return found.differences
    found.check(f"{path}.answer.text", other.answer.text, answer.text)
    found.check(f"{path}.answer.by", other.answer.by, usernames[answer.by])
    found.time(f"{path}.answer.at", other.answer.at, answer.at)
    found.check(f"{path}.answer.delivered", other.answer.delivered, answer.delivered)
    return found.differences


def _questions(found: _Found, chunk: WaitingOnHuman | Running, declared: Declared, held: HeldChunk) -> None:
    """Pair each declared question with a held one of its text, so questions sharing a text match in any order."""
    if len(held.questions) != len(chunk.questions):
        found.check("questions", len(held.questions), len(chunk.questions))
        return

    def compare(index: int, other: int) -> list[Difference]:
        return _question(found.key, index, chunk.questions[index], held.questions[other], declared.usernames)

    texts = [[j for j, other in enumerate(held.questions) if other.text == q.text] for q in chunk.questions]
    exact = [[j for j in candidates if not compare(i, j)] for i, candidates in enumerate(texts)]
    paired: dict[int, int] = {}

    def pair(index: int, seen: set[int]) -> bool:
        for other in exact[index]:
            if other not in seen:
                seen.add(other)
                if other not in paired or pair(paired[other], seen):
                    paired[other] = index
                    return True
        return False

    unpaired = [index for index in range(len(chunk.questions)) if not pair(index, set())]
    spare = [j for j in range(len(held.questions)) if j not in paired]
    for index in unpaired:
        other = next((j for j in spare if j in texts[index]), None)
        if other is None:
            found.check(f"questions.{index}.text", None, chunk.questions[index].text)
            continue
        spare.remove(other)
        found.differences.extend(compare(index, other))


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
    elif isinstance(chunk, Running):
        _questions(found, chunk, declared, held)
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
    if "after" in chunk.model_fields_set:
        found.check("after", sorted(held.after), sorted(chunk.after))
    if isinstance(chunk, Claimed):
        found.check("environments", list(held.environments), chunk.environments)
    _artifacts(found, declared, held)
    _bounces(found, chunk, held)
    found.differences.extend(usage_differences(chunk, declared.usage, held.usage))
    if status == chunk.status:
        _status_facts(found, declared, held)
    return found.differences
