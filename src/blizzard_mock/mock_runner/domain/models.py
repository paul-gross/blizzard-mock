"""The mock runner's driver state and control-request bodies.

``Held`` is the mock runner's copy of the lease it is working. The drive
bodies are the mock's own control vocabulary (``/_drive/*``): a test tells
the driver which chunk to claim and which choice to complete with.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field


@dataclass
class Held:
    """A claimed chunk the driver is working: the fence epoch and the current node.

    ``route_token`` is the plaintext the claim response returned once.
    """

    chunk_id: str
    epoch: int
    from_node_id: str
    route_token: str | None = None
    lease_id: str | None = None
    last_submission: dict[str, Any] = field(default_factory=dict[str, Any])


class RegisterBody(BaseModel):
    """POST /_drive/register — register (or heartbeat) with the hub. ``capabilities`` is
    settable directly over the wire, each entry the raw ``{harness_id, version?, tiers?, supported_models?,
    default?, available?}`` shape, letting a test drive a chosen capability snapshot without a
    real harness adapter behind it."""

    #: Left out, the driver reports one default binding, as a live runner always reports at least one;
    #: an explicit ``[]`` reports none, which the hub matches to nothing.
    capabilities: list[dict[str, Any]] | None = None
    #: The runner's declared subscription roster, settable directly, mirroring ``capabilities``.
    subscriptions: list[dict[str, Any]] | None = None
    #: The throttles the runner reports as saying no, settable directly; left out, the driver sends no report at all,
    #: as a runner that predates it.
    declining: list[dict[str, Any]] | None = None
    shell_checks: bool | None = None


class PeekMatchedBody(BaseModel):
    """POST /_drive/peek-matched — the matched fleet peek: ``POST {hub}/api/fleet/queue/peek``
    under this driver's bearer token. ``capabilities`` is the same raw snapshot shape as
    ``RegisterBody``'s. ``enrolled=False`` drives the tokenless case: no token presented, so
    the hub refuses it ``401``."""

    capabilities: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    policy: str = "pass-over"
    enrolled: bool = True
    shell_checks: bool | None = None
    shell_only: bool | None = None


class ClaimBody(BaseModel):
    """POST /_drive/claim — claim a chunk using the supplied environment identities."""

    chunk_id: str
    environment_ids: list[str] = Field(default_factory=lambda: ["e1"])
    shell_checks: bool | None = None


class CheckPlanBody(BaseModel):
    """Use the held fence by default; explicit fields drive stale and foreign requests."""

    chunk_id: str
    lease_id: str | None = None
    route_token: str | None = None
    epoch: int | None = None
    from_node_id: str | None = None


class ClaimNextBody(BaseModel):
    """POST /_drive/claim-next — peek, select, and claim in one call.

    ``strict`` mirrors the real runner's ``[queue] strict``: off (the default) reaches
    past a marked head for the first unmarked entry, ``True`` holds at a marked head."""

    environment_ids: list[str] = Field(default_factory=lambda: ["e1"])
    strict: bool = False


class RecoveryRekeyBody(BaseModel):
    chunk_id: str
    route_id: str


class ReleaseThrottledBody(BaseModel):
    chunk_id: str
    epoch: int
    route_id: str
    route_token: str


class ReleaseIncompleteBindingBody(BaseModel):
    chunk_id: str
    kind: Literal["incomplete-binding"] = "incomplete-binding"
    epoch: int
    route_token: str
    route_id: str
    workspace_id: str
    environment_ids: list[str]
    local_environment_ids: list[str]
    local_workspace_ids: list[str | None]


class ReleaseActiveDormantBody(BaseModel):
    chunk_id: str
    kind: Literal["active-dormant"]
    epoch: int
    route_id: str
    workspace_id: str
    environment_ids: list[str]


class CompleteBody(BaseModel):
    """POST /_drive/complete — complete the held node-step with a judgement choice.

    ``artifacts``/``check_results`` are settable directly over the wire.
    """

    chunk_id: str
    choice: str
    reason: str | None = None
    reason_truncated: bool = False
    artifacts: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    check_results: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])


class ChunkQueryBody(BaseModel):
    """POST /_drive/get-chunk — read a chunk's detail over the wire."""

    chunk_id: str


class ChunkStatusesQueryBody(BaseModel):
    """POST /_drive/chunk-statuses — read a batch of chunk statuses over the wire."""

    chunk_ids: list[str]


class GitCommitDeclarationBody(BaseModel):
    """POST /api/leases/{lease_id}/git-commits — the served route's wire body, mirroring
    the real runner's ``wire.git_commits.GitCommitDeclarationRequest``.
    ``forge`` is worker-declared (decision R7) — carried verbatim, no hub interaction: the
    declaration is purely local to the (mock) runner, exactly as it is on the real one."""

    forge: str
    repo: str
    branch: str
    commit: str


class DeclareGitCommitBody(BaseModel):
    """POST /_drive/declare-git-commit — drive a git-commit declaration directly
    against the mock runner's own local store, without a raw
    client to the lease-scoped served route.
    """

    lease_id: str
    forge: str
    repo: str
    branch: str
    commit: str


class LeaseQueryBody(BaseModel):
    """POST /_drive/get-git-commits — read back a lease's declared git commits."""

    lease_id: str


class EscalateBody(BaseModel):
    """POST /_drive/escalate — report retries-exhausted as an ``escalation.recorded`` fact,
    fenced by the held lease's own epoch."""

    chunk_id: str
    takeover_command: str = ""
    #: The ``blizzard runner takeover`` wrapped entry point,
    #: carried alongside the raw ``takeover_command``.
    wrapped_takeover_command: str = ""
    cause: str | None = None
    detail: str | None = None


class DecideBody(BaseModel):
    """POST /_drive/decide — submit a decision at the held node (a runner-config gate
    parks the chunk). ``choice`` is accepted for drive-body symmetry but is cosmetic:
    the real ``DecisionSubmission`` carries no choice — mirroring
    ``ClaimBody.environment_ids``."""

    chunk_id: str
    choice: str | None = None


class AskBody(BaseModel):
    """POST /_drive/ask — push a ``question.asked`` fact, minting a pollable question
    hub-side. ``harness_id`` rides through unresolved — ``MockRunnerService.ask``
    is the one place ``None`` resolves to the Claude Code compatibility value."""

    chunk_id: str
    question: str
    options: list[str] = Field(default_factory=list[str])
    harness_id: str | None = None


class PollAnswerBody(BaseModel):
    """POST /_drive/poll-answer — GET the question's current answer state."""

    question_id: str


class PushTranscriptBody(BaseModel):
    """POST /_drive/push-transcript — push one transcript segment record via
    ``POST /transcripts``, the transcript lane's counterpart to
    ``AskBody``'s ``/events`` push. ``turns`` defaults to one placeholder turn when
    empty; ``harness_id`` rides through unresolved, same as ``AskBody``'s."""

    chunk_id: str
    segment_id: str = "sg_mock"
    turns: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    final: bool = False
    record_truncated: bool = False
    harness_id: str | None = None


class PauseBody(BaseModel):
    """POST /_drive/pause — push a runner-scoped ``runner.locally_paused`` fact."""

    by: str = "operator"
    reason: str | None = None


class ResumeBody(BaseModel):
    """POST /_drive/resume — push a runner-scoped ``runner.locally_resumed`` fact."""

    by: str = "operator"


class ReportEventBody(BaseModel):
    """POST /_drive/report-event — push one ``event.recorded`` operational-event fact.
    ``chunk_id`` is optional: a runner-scoped event names none."""

    severity: str
    kind: str
    message: str
    chunk_id: str | None = None
    lease_id: str | None = None
    node_name: str | None = None
    detail: dict[str, Any] | None = None


class ReportExternalUsageBody(BaseModel):
    """POST /_drive/report-external-usage — push one
    ``external_subscription_usage.sampled`` fact naming an arbitrary ``slug``,
    without waiting on a real runner's sampling cadence. ``name`` is optional — additive on
    the real wire, omitted defaults to ``slug`` at the hub."""

    #: The declared subscription this sample belongs to. Narrow on purpose: the drive
    #: plane still documents and enforces the shape a real runner reports.
    slug: str = ""
    sampled_at: str
    windows: list[dict[str, Any]] = Field(default_factory=list[dict[str, Any]])
    name: str | None = None
    #: The malformed-slug lever. Set it to push this value as the fact's ``slug``
    #: unnarrowed, so a test can prove the hub's own intake rejects a shape the drive
    #: plane would never produce. Rejection is the hub's job, not this model's — which
    #: is exactly what such a test asserts.
    raw_slug: Any | None = None

    def pushed_slug(self) -> Any:
        """The value to send as the fact's ``slug`` — the lever when set, else ``slug``."""
        return self.slug if self.raw_slug is None else self.raw_slug


class ReportExternalUsageMissBody(BaseModel):
    """POST /_drive/report-external-usage-miss — push one ``external_subscription_usage.missed``
    fact naming an arbitrary ``slug``, the miss-half sibling of
    :class:`ReportExternalUsageBody`. ``name`` is optional (the hub defaults it to ``slug``);
    ``reason`` is the sampler's closed-set miss reason — never a token, refresh token, or path."""

    #: The declared subscription this miss belongs to — narrow on purpose, like :attr:`ReportExternalUsageBody.slug`.
    slug: str = ""
    missed_at: str
    reason: str
    name: str | None = None
    #: The malformed-slug lever, mirroring :attr:`ReportExternalUsageBody.raw_slug`.
    raw_slug: Any | None = None

    def pushed_slug(self) -> Any:
        """The value to send as the fact's ``slug`` — the lever when set, else ``slug``."""
        return self.slug if self.raw_slug is None else self.raw_slug
