"""Strict fixture document and nested authoring models."""

import re
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from ..enums import (
    ClosureKind,
    EscalationCause,
    EventKind,
    ItemOutcome,
    Lever,
    MissReason,
    Priority,
    Role,
    UsageKind,
    VersionRefusal,
)
from .configuration import (
    Cadence,
    Credential,
    Forge,
    Project,
    Repository,
    Routine,
    Scope,
    Settings,
    Urgency,
    WorkSource,
)
from .filler import EventFiller, Text, ThreadFiller, Transcript, UsageFiller
from .shared import Key, Model, When


class Fixture(Model):
    fixture: Literal[1]
    name: str


class Secret(Model):
    name: str
    value: str


class Person(Model):
    key: Key
    username: str
    display_name: str
    email: str
    role: Role


class Invitation(Model):
    key: Key
    email: str
    role: Role
    at: When
    expires: When = "+7d"


class ShellFixture(Fixture):
    kind: Literal["shell"]
    forges: list[Forge] = Field(default_factory=list[Forge])
    secrets: list[Secret] = Field(default_factory=list[Secret])
    credentials: list[Credential] = Field(default_factory=list[Credential])
    work_sources: list[WorkSource] = Field(default_factory=list[WorkSource])
    repositories: list[Repository] = Field(default_factory=list[Repository])
    projects: list[Project] = Field(default_factory=list[Project])
    urgencies: list[Urgency] = Field(default_factory=list[Urgency])
    urgency_order: list[str] = Field(default_factory=list[str])
    settings: Settings | None = None
    people: list[Person] = Field(default_factory=list[Person])
    invitations: list[Invitation] = Field(default_factory=list[Invitation])


class RepoRef(Model):
    owner: str
    name: str
    default_branch: str


class Commit(Model):
    message: str
    author: Key
    at: When
    files: dict[str, str]


class CodebaseFixture(Fixture):
    kind: Literal["codebase"]
    repo: RepoRef
    history: list[Commit]


class RepoLabels(Model):
    repo: Key
    names: list[str]


class Comment(Model):
    author: Key
    at: When = "-1d"
    body: Text


class Thread(Model):
    generate: ThreadFiller


class Issue(Model):
    key: Key
    repo: Key
    title: str
    body: Text
    labels: list[str] = Field(default_factory=list[str])
    author: Key
    at: When = "-1d"
    state: Literal["open", "closed"] = "open"
    state_reason: Literal["completed", "not_planned"] | None = None
    comments: list[Comment] | Thread = Field(default_factory=list[Comment])

    @model_validator(mode="after")
    def valid_state(self) -> Self:
        if self.state == "open" and self.state_reason is not None:
            raise ValueError("state_reason is only valid for a closed issue")
        return self


class HubItem(Model):
    key: Key
    source: Literal["hub"]
    project: Key
    title: str
    body: str
    stated_priority: Priority | None = None
    urgency: Key | None = None


class BacklogFixture(Fixture):
    kind: Literal["backlog"]
    labels: list[RepoLabels] = Field(default_factory=list[RepoLabels])
    issues: list[Issue] = Field(default_factory=list[Issue])
    hub_items: list[HubItem] = Field(default_factory=list[HubItem])


class GraphDefinition(Model):
    definition: dict[str, object]

    @model_validator(mode="after")
    def has_name(self) -> Self:
        if not isinstance(self.definition.get("name"), str) or not self.definition["name"]:
            raise ValueError("graph definition requires a name")
        return self


class GraphsFixture(Fixture):
    kind: Literal["graphs"]
    packaged: list[str] = Field(default_factory=list[str])
    graphs: list[GraphDefinition] = Field(default_factory=list[GraphDefinition])


class Closure(Model):
    kind: ClosureKind
    item_outcome: ItemOutcome | None = None
    by: Key
    at: When

    @model_validator(mode="after")
    def valid_outcome(self) -> Self:
        if (self.kind == "accepted") != (self.item_outcome is not None):
            raise ValueError("item_outcome is required exactly for accepted closures")
        return self


class Proposal(Model):
    key: Key
    routine: Key
    class_: str = Field(alias="class")
    at: When
    title: str
    body: Text
    closure: Closure | None = None


class GardeningFixture(Fixture):
    kind: Literal["gardening"]
    scopes: list[Scope] = Field(default_factory=list[Scope])
    routines: list[Routine] = Field(default_factory=list[Routine])
    cadences: list[Cadence] = Field(default_factory=list[Cadence])
    proposals: list[Proposal] = Field(default_factory=list[Proposal])


Presence = Literal["online", "offline", "never-connected"]


class Subscription(Model):
    slug: Key
    name: str
    provider: str


class Workspace(Model):
    workspace_id: str
    env_capacity: int
    claim_limit: int = 1


class Window(Model):
    window: str
    utilization_pct: float
    resets_at: When
    window_seconds: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def duration(self) -> Self:
        if self.window_seconds is None and not re.fullmatch(r"[1-9][0-9]*[smhd]", self.window):
            raise ValueError("window_seconds is required for a non-duration window")
        return self


class UsageSample(Model):
    subscription: Key
    at: When
    windows: list[Window]
    fingerprint: str | None = None


class UsageMiss(Model):
    subscription: Key
    at: When
    reason: MissReason


class Declining(Model):
    lever: Lever
    subscription: Key | None = None
    detail: str
    until: When | None = None


class Brake(Model):
    at: When
    by: Key | None = None
    reason: str | None = None


class Capability(Model):
    harness_id: str
    version: str
    default: bool = False
    available: bool = True
    supported_models: list[str] = Field(default_factory=list[str])


class Host(Model):
    key: Key
    name: str
    presence: Presence
    last_seen: When | None = None
    workspaces: list[Workspace] = Field(default_factory=list[Workspace])
    subscriptions: list[Subscription] = Field(default_factory=list[Subscription])
    usage_samples: list[UsageSample] = Field(default_factory=list[UsageSample])
    usage_misses: list[UsageMiss] = Field(default_factory=list[UsageMiss])

    @model_validator(mode="after")
    def valid_presence(self) -> Self:
        if self.last_seen is not None and self.presence != "offline":
            raise ValueError("last_seen is only valid for offline presence")
        return self


class Binding(Model):
    project: Key
    workspace: str


class Runner(Model):
    key: Key
    name: str
    presence: Presence
    last_seen: When | None = None
    capabilities: list[Capability] = Field(default_factory=list[Capability])
    gates: list[str] = Field(default_factory=list[str])
    version: str | None = None
    version_refused: VersionRefusal | None = None
    declining: list[Declining] = Field(default_factory=list[Declining])
    fleet_paused: Brake | None = None
    local_paused: Brake | None = None
    retired: Brake | None = None
    host: Key | None = None
    subscription: Key | None = None
    bindings: list[Binding] = Field(default_factory=list[Binding])
    agents: int | None = Field(default=None, gt=0)
    subscriptions: list[Subscription] | None = None
    projects: list[Key] = Field(default_factory=list[Key])
    usage_samples: list[UsageSample] = Field(default_factory=list[UsageSample])
    usage_misses: list[UsageMiss] = Field(default_factory=list[UsageMiss])

    @model_validator(mode="after")
    def valid_presence(self) -> Self:
        if self.last_seen is not None and self.presence != "offline":
            raise ValueError("last_seen is only valid for offline presence")
        return self


class RunnersFixture(Fixture):
    kind: Literal["runners"]
    hosts: list[Host] = Field(default_factory=list[Host])
    runners: list[Runner] = Field(default_factory=list[Runner])


class Step(Model):
    node: str
    at: When
    choice: str | None = None
    reason: str | None = None


class PullRequest(Model):
    repo: Key
    branch: str
    state: Literal["open", "merged", "closed"]
    at: When | None = None
    checks: Literal["pending", "passed"] | None = None
    title: str | None = None
    body: Text | None = None
    commits: list[Commit] = Field(default_factory=list[Commit])


class Artifact(Model):
    name: str
    kind: Literal["git_commit", "asset"]
    node: str
    repo: Key | None = None
    branch: str | None = None
    content: Text | None = None


class Usage(Model):
    kind: UsageKind
    node: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0
    cache_create_tokens: int = 0
    cost_usd: float | None
    estimated_cost_usd: float | None = None


class Bounce(Model):
    cause: str
    at: When


class Escalation(Model):
    cause: EscalationCause
    at: When
    detail: str | None = None


class Answer(Model):
    text: str
    by: Key
    at: When
    #: Whether the agent has resumed with the answer.
    delivered: bool = False


class Question(Model):
    text: str
    options: list[str] = Field(default_factory=list[str])
    at: When = "-30m"
    answer: Answer | None = None


class Decision(Model):
    imposed_by: Key | None = None


class Takeover(Model):
    by: Key
    at: When


class Stop(Model):
    at: When
    by: Key


class ChunkBase(Model):
    key: Key
    work: list[Key] = Field(min_length=1)
    project: Key | None = None
    graph: str | None = None
    urgency: Key | None = None
    repositories: list[Key] = Field(default_factory=list[Key])
    runner: Key | None = None
    after: list[Key] = Field(default_factory=list[Key])
    #: When the chunk was minted; unset, the apply mints it as its first dated fact allows.
    minted: When | None = None
    node: str | None = None
    history: list[Step] = Field(default_factory=list[Step])
    pull_requests: list[PullRequest] = Field(default_factory=list[PullRequest])
    artifacts: list[Artifact] = Field(default_factory=list[Artifact])
    usage: list[Usage] | UsageFiller = Field(default_factory=list[Usage])
    bounces: list[Bounce] = Field(default_factory=list[Bounce])
    transcript: Transcript | None = None


class NotReady(ChunkBase):
    status: Literal["not_ready"]


class Ready(ChunkBase):
    status: Literal["ready"]


class Claimed(ChunkBase):
    """A status whose claimed chunk holds a live route."""

    #: The environments the live route holds, in order; none keeps the hub's default of one wanted.
    environments: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list[str])


class Running(Claimed):
    status: Literal["running"]
    # Pydantic requires these fields in this discriminator branch.
    node: str  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]
    runner: Key  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]
    questions: list[Question] = Field(default_factory=list[Question])


class Delivering(Claimed):
    status: Literal["delivering"]
    # Pydantic requires these fields in this discriminator branch.
    node: str  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]
    runner: Key  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]


class Paused(Claimed):
    status: Literal["paused"]
    paused: Stop


class WaitingOnHuman(Claimed):
    status: Literal["waiting_on_human"]
    # Pydantic requires these fields in this discriminator branch.
    node: str  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]
    runner: Key  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]
    questions: list[Question] = Field(default_factory=list[Question])
    decision: Decision | None = None

    @model_validator(mode="after")
    def exactly_one(self) -> Self:
        if bool(self.questions) == (self.decision is not None):
            raise ValueError("provide questions or a decision, exactly one")
        return self


class NeedsHuman(Claimed):
    status: Literal["needs_human"]
    # Pydantic requires this field in this discriminator branch.
    node: str  # pyright: ignore[reportIncompatibleVariableOverride, reportGeneralTypeIssues]
    escalation: Escalation
    takeover: Takeover | None = None


class Done(ChunkBase):
    status: Literal["done"]


class Stopped(ChunkBase):
    status: Literal["stopped"]
    stopped: Stop


Chunk = Annotated[
    NotReady | Ready | Running | Delivering | Paused | WaitingOnHuman | NeedsHuman | Done | Stopped,
    Field(discriminator="status"),
]


class ChunkDefaults(Model):
    graph: str | None = None
    project: Key | None = None
    urgency: Key | None = None


class Event(Model):
    key: Key | None = None
    kind: EventKind
    at: When
    chunk: Key | None = None
    runner: Key | None = None
    message: str = ""


class ActivityFixture(Fixture):
    kind: Literal["activity"]
    defaults: ChunkDefaults | None = None
    chunks: list[Chunk] = Field(default_factory=list[Chunk])
    events: list[Event] = Field(default_factory=list[Event])
    generate: EventFiller | None = None


AnyFixture = Annotated[
    ShellFixture
    | CodebaseFixture
    | BacklogFixture
    | GraphsFixture
    | GardeningFixture
    | RunnersFixture
    | ActivityFixture,
    Field(discriminator="kind"),
]
