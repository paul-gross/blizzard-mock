"""Wire-mirror response bodies — byte-compatible with the hub OpenAPI a runner reads.

Every model here mirrors a hub response schema without ``blizzard`` being a
dependency. Field-set agreement — and each model's declared omissions — is
asserted against the committed hub OpenAPI by ``tests/test_wire_parity.py``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from blizzard_mock.mock_hub.domain.models import (
    ApplyOutcome,
    ChunkCostSpec,
    ChunkDeleteRefusal,
    Executor,
    GardenProposalClosureKind,
    GardenProposalItemOutcome,
    GardenProposalOrigin,
    JudgedBy,
    SessionMode,
)


class EnvelopeChoice(BaseModel):
    name: str
    description: str
    requires_checks: bool = False  # gate this edge on green checks


class RotatePolicyView(BaseModel):
    """A declared session's rotation bounds — mirrors
    ``winter_fleet.wire.envelope.RotatePolicyView``."""

    max_context_tokens: int | None = None
    max_transcript_bytes: int | None = None
    max_invocations: int | None = None


class ProducesEntry(BaseModel):
    name: str
    kind: str = "asset"


class NodeConfig(BaseModel):
    mode: Literal["agent", "shell"] | None = None
    node_id: str
    node_name: str
    executor: Executor
    session: SessionMode
    # The session reference target — the parsed `<name>` of a
    # `resume:<name>`/`fresh:<name>` form; null for the bare forms.
    session_source: str | None = None
    # The **effective** session declaration for this node-step, already
    # merged hub-side (declaration over chunk default, field by field).
    session_name: str | None = None
    session_model: list[str] = Field(default_factory=list[str])
    session_effort: str | None = None
    session_harnesses: list[str] = Field(default_factory=list[str])
    session_compaction_window: str | None = None
    session_rotate: RotatePolicyView | None = None
    judged_by: JudgedBy
    checks: list[str] = Field(default_factory=list[str])
    checks_cwd: str | None = None  # where the runner runs `checks:`
    checks_timeout: int | None = None  # per-check timeout in seconds
    time_limit_seconds: int | None = None  # wall-clock bound on one attempt, in seconds
    produces: list[ProducesEntry] = Field(default_factory=list[ProducesEntry])
    retries_max: int | None = None
    nudges: int | None = None  # per-attempt resumes of an exit leaving `produces:` unmet
    acts_on_hub: bool = False  # whether the node's agent acts on the hub
    choices: list[EnvelopeChoice] = Field(default_factory=list[EnvelopeChoice])


class GraphArtifact(BaseModel):
    """One graph-scoped artifact baked into the mint — mirrors
    ``winter_fleet.wire.envelope.GraphArtifact``."""

    name: str
    kind: str
    content: str


class SystemArtifactView(BaseModel):
    """One published ``ArtifactScope.SYSTEM`` document — mirrors
    ``winter_fleet.wire.system_artifact.SystemArtifactView``."""

    name: str
    content: str


class EnvelopeArtifact(BaseModel):
    name: str
    kind: str
    node_name: str
    epoch: int
    repo: str | None = None
    branch_name: str | None = None
    commit_hash: str | None = None
    content: str | None = None


class ArtifactView(EnvelopeArtifact):
    key: str
    node_id: str
    recorded_at: str | None = None
    produced_at: str | None = None
    branch_url: str | None = None


class NodeEnvelope(BaseModel):
    chunk_id: str
    graph_id: str
    graph_name: str | None = None
    epoch: int
    node: NodeConfig
    prompt: str | None
    judgement_prompt: str | None
    work_refs: list[dict[str, str]] = Field(default_factory=list[dict[str, str]])
    artifacts: list[EnvelopeArtifact] = Field(default_factory=list[EnvelopeArtifact])
    graph_artifacts: list[GraphArtifact] = Field(default_factory=list[GraphArtifact])


class RouteClaimResponse(BaseModel):
    chunk_id: str
    runner_id: str
    workspace_id: str
    environment_ids: list[str]
    envelope: NodeEnvelope
    route_token: str


class RouteTokenRekeyResponse(BaseModel):
    chunk_id: str
    route_token: str


class ReleaseResponse(BaseModel):
    chunk_id: str
    released_id: int


class RouteClaimConflict(BaseModel):
    chunk_id: str
    held_by_runner_id: str
    detail: str = "chunk already claimed"


class ApplyResponse(BaseModel):
    outcome: ApplyOutcome
    next_envelope: NodeEnvelope | None = None
    detail: str | None = None


class RouteView(BaseModel):
    runner_id: str
    # The holder's name — display only, absent when the registry holds no such runner.
    runner_name: str | None = None
    workspace_id: str
    environment_ids: list[str] = Field(default_factory=list[str])


class ChunkEscalationView(BaseModel):
    epoch: int
    takeover_command: str
    # The ``blizzard runner takeover`` wrapped entry point; empty whenever the
    # runner didn't compose one.
    wrapped_takeover_command: str = ""
    cause: str | None = None
    detail: str | None = None


class QuestionView(BaseModel):
    question_id: str
    chunk_id: str
    node_id: str | None = None
    session_id: str | None = None
    harness_id: str | None = None
    runner_id: str
    runner_name: str | None = None
    epoch: int
    question: str
    options: list[str] = Field(default_factory=list[str])
    asked_at: str
    answered: bool = False
    answer: str | None = None
    answered_by: str | None = None
    answered_at: str | None = None
    # The return leg: the ``answer.delivered`` fact landed.
    delivered: bool = False
    delivered_at: str | None = None
    # A restart answered the question for the system. The mock hub has no restart, so it stays False.
    superseded: bool = False
    # The asking chunk's project — its id, current slug and display name.
    project_id: str | None = None
    project_slug: str | None = None
    project_name: str | None = None


class HubAdvanceResponse(BaseModel):
    chunk_id: str
    status: str
    ran: bool
    outcome_choice: str | None = None
    to_node_name: str | None = None
    detail: str = ""


class UrgencyRef(BaseModel):
    """The urgency a chunk carries, by id and slug — mirrors ``winter_fleet.wire.urgency.UrgencyRef``."""

    urgency_id: str
    slug: str


class ChunkDetail(BaseModel):
    artifacts: list[ArtifactView] = Field(default_factory=list[ArtifactView])
    chunk_id: str
    graph_id: str
    environments_wanted: int = 1
    status: str
    current_node_id: str | None
    latest_epoch: int | None
    history: list[dict[str, object]] = Field(default_factory=list[dict[str, object]])
    work_refs: list[dict[str, str]] = Field(default_factory=list[dict[str, str]])
    # The chunk's default model preference and effort, mirrored
    # so a real runner's wire model deserializes the mock's replies unchanged.
    default_model: list[str] = Field(default_factory=list[str])
    default_effort: str | None = None
    # The chunk's default harness preference — the `default_model` shape.
    default_harnesses: list[str] = Field(default_factory=list[str])
    route: RouteView | None = None
    # The operator-verb affordances the real hub derives from status and node, each
    # computed the real hub's way from the mock's own status and node.
    pausable: bool = False
    status_if_paused: str | None = None
    completable: bool = False
    deletable: bool = False
    delete_refusal: ChunkDeleteRefusal | None = None
    promotable: bool = False
    graph_editable: bool = False
    terminal: bool = False
    current_node_terminal: bool = False
    # Whether the chunk waits on an unmet prerequisite in a project the caller cannot see.
    blocked_elsewhere: bool = False
    escalation: ChunkEscalationView | None = None
    questions: list[QuestionView] = Field(default_factory=list[QuestionView])
    # The project the chunk belongs to — its id, current slug and display name.
    project_id: str | None = None
    project_slug: str | None = None
    project_name: str | None = None
    # The urgency the chunk carries; the mock seeds none, so it reads as a hub predating the field.
    urgency: UrgencyRef | None = None


class ChunkUsageTotalView(ChunkCostSpec):
    """A chunk's derived usage/cost total — mirrors ``winter_fleet.wire.chunk.ChunkUsageTotalView``;
    zero when nothing was seeded."""


class ChunkStatusView(BaseModel):
    """One chunk's tick-relevant status — mirrors ``winter_fleet.wire.chunk.ChunkStatusView``,
    the slim batch projection ``GET /api/fleet/chunk-statuses`` returns. Carries only the
    fields the mock can derive from ``ChunkState``; ``pause``/``restart_epochs``/``decision``
    are omitted, as in :class:`ChunkDetail`. ``cost`` is the seeded total, else zero."""

    chunk_id: str
    status: str
    route_runner_id: str | None = None
    route_id: str | None = None
    route_workspace_id: str | None = None
    route_environment_ids: list[str] | None = None
    environments_wanted: int | None = None
    latest_epoch: int | None = None
    cost: ChunkUsageTotalView = Field(default_factory=ChunkUsageTotalView)
    # The project the chunk belongs to — its id, current slug and display name.
    project_id: str | None = None
    project_slug: str | None = None
    project_name: str | None = None


class BlockedView(BaseModel):
    prerequisite_chunk_id: str


class RepositoryTarget(BaseModel):
    repository_id: str
    repository_slug: str
    owner: str
    repo: str
    base_branch: str
    history: str = "any"
    inherited: bool


class Candidate(BaseModel):
    slug: str
    timeout_seconds: int = Field(gt=0)
    command: str = Field(repr=False, min_length=1)
    policy: str
    target: RepositoryTarget | None
    origins: list[str]
    repository_name: str | None


class Plan(BaseModel):
    project_id: str
    candidates: list[Candidate]
    timeout_seconds: int = Field(gt=0)


class QueuePeekEntry(BaseModel):
    shell_node: bool = False
    chunk_id: str
    graph_id: str
    environments_wanted: int = 1
    position: int
    work_refs: list[dict[str, str]] = Field(default_factory=list[dict[str, str]])
    blocked: BlockedView | None = None
    # Whether an unmet prerequisite is hidden from the caller and therefore omitted from blocked.
    blocked_elsewhere: bool = False
    # The project the chunk belongs to — its id, current slug and display name.
    project_id: str | None = None
    project_slug: str | None = None
    project_name: str | None = None
    # The urgency the chunk carries; the mock seeds none, so it reads as a hub predating the field.
    urgency: UrgencyRef | None = None
    # The chunk's repository targets, named on the matched peek alone; the mock models no project repositories, so
    # the matched peek names none.
    repository_targets: list[RepositoryTarget] | None = None


class QueuePeekResponse(BaseModel):
    entries: list[QueuePeekEntry] = Field(default_factory=list[QueuePeekEntry])


class ExternalSubscriptionUsageWindowView(BaseModel):
    window: str
    utilization_pct: float
    resets_at: str
    window_seconds: int


class SubscriptionUsageView(BaseModel):
    """One reported subscription's newest sampled usage, carrying its identity —
    mirrors ``winter_fleet.wire.runner.SubscriptionUsageView``.
    ``sampled_at`` is ``None`` for a miss-only row — ``condition``
    carries the reason in that case, and ``windows`` is empty."""

    slug: str
    name: str
    sampled_at: str | None = None
    windows: list[ExternalSubscriptionUsageWindowView] = Field(
        default_factory=list[ExternalSubscriptionUsageWindowView]
    )
    condition: str | None = None
    miss_reason: str | None = None
    missed_at: str | None = None
    fingerprint: str | None = None


class RunnerCapabilityView(BaseModel):
    """One harness binding a registered runner reported it can execute —
    mirrors ``winter_fleet.wire.runner.RunnerCapability``, the output counterpart to
    ``deps.RunnerCapabilityBody``."""

    harness_id: str
    version: str | None = None
    tiers: list[str] = Field(default_factory=list[str])
    supported_models: list[str] = Field(default_factory=list[str])
    default: bool = False
    available: bool = True


class ServedProjectView(BaseModel):
    """One entry of the projects a runner serves — mirrors ``winter_fleet.wire.runner.ServedProjectView``: the
    ``entry`` as declared, a project id or slug, and the project it resolves to in the runner's tenant;
    ``project_id``, ``slug``, ``name`` and ``color`` are ``None`` for an entry no project answers to."""

    entry: str
    project_id: str | None = None
    slug: str | None = None
    name: str | None = None
    color: str | None = None
    claimable: bool = False


class RunnerBindingView(BaseModel):
    """A runner's binding as the hub holds it — mirrors ``winter_fleet.wire.runner.RunnerBindingView``.
    ``workspace_unreported`` is derived on read from the host's latest report."""

    project: str
    workspace_id: str
    workspace_unreported: bool = False


class RunnerDecliningView(BaseModel):
    """One throttle a runner reported as saying no — mirrors ``winter_fleet.wire.runner.RunnerDecliningView``."""

    lever_kind: str
    detail: str
    subscription: str | None = None
    until: str | None = None


class RunnerView(BaseModel):
    runner_id: str
    runner_name: str | None = None
    workspace_id: str
    registered_at: str
    last_seen_at: str
    online: bool
    # Two brakes: the fleet's, and the runner's own reported-up
    # one. The mock only models the first.
    hub_paused: bool
    locally_paused: bool = False
    locally_paused_by: str | None = None
    locally_paused_reason: str | None = None
    env_capacity: int | None = None
    # The agents the runner declared it runs at once; ``None`` from a runner that predates the shared count.
    agents: int | None = None
    # Every reported per-slug sample, empty when no sample was reported.
    subscriptions: list[SubscriptionUsageView] = Field(default_factory=list[SubscriptionUsageView])
    # The runner's reported capability snapshot — every harness/tier it can execute right now.
    capabilities: list[RunnerCapabilityView] = Field(default_factory=list[RunnerCapabilityView])
    # Retired runners hold no token, so a fleet read only ever renders these at their defaults.
    retired: bool = False
    retired_at: str | None = None
    retired_by: str | None = None
    # The node names the runner declared it holds for a human decision.
    gates: list[str] = Field(default_factory=list[str])
    # The projects the runner serves, one entry per declared entry.
    projects: list[ServedProjectView] = Field(default_factory=list[ServedProjectView])
    # The bindings the runner declared, flagged against its host's latest report; ``None`` when it sent none.
    bindings: list[RunnerBindingView] | None = None
    subscription: str | None = None
    subscription_unrostered: bool = False
    # The throttles the runner last reported as saying no; empty when none, or when it sent none.
    declining: list[RunnerDecliningView] = Field(default_factory=list[RunnerDecliningView])


class VersionWindowView(BaseModel):
    floor: str
    ceiling: str


class RunnerVersionRefusal(BaseModel):
    """The legacy no-type version refusal, retained for older-hub simulations."""

    reason: str
    runner_version: str | None = None
    hub_version: str
    floor: str
    detail: str


class RunnerVersionProblem(RunnerVersionRefusal):
    type: Literal["urn:blizzard:problem:runner-version"]
    title: str
    instance: str
    status: int | None = None


class RunnerRegistrationResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.runner.RunnerRegistrationResponse`` — the id the caller's token
    names, the name the registration recorded, whether it was the first since the add, and the
    tenant the runner serves, with the projects it serves there. Registration doubles as the
    heartbeat, so a renamed tenant or project reaches the runner on its next tick."""

    runner_id: str
    runner_name: str | None = None
    first_registration: bool
    # The tenant the runner was added in, and that tenant's current name. The mock always fills
    # both; the real model leaves them optional for a hub that predates tenants.
    tenant_id: str | None = None
    tenant_name: str | None = None
    # The declaration the registration left stored, as the hub resolved it. The mock always fills it; the
    # real model leaves it optional for a hub that predates projects.
    projects: list[ServedProjectView] | None = None
    # The bindings the registration left stored, each flagged against the host's latest report.
    bindings: list[RunnerBindingView] | None = None
    subscription: str | None = None
    subscription_unrostered: bool = False
    hub_version: str | None = None
    window: VersionWindowView | None = None
    # The digest of the stated mark's icon when the hub does not hold it.
    mark_icon_wanted: str | None = None


class RunnerAddResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.runner.RunnerAddResponse`` — the minted id and its bearer token,
    returned once."""

    runner_id: str
    runner_name: str
    token: str


class RunnerEnrollmentResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.runner.RunnerEnrollmentResponse`` — a rotated token, returned once."""

    runner_id: str
    token: str


class HostRunnerView(BaseModel):
    """Mirrors ``winter_fleet.wire.host.HostRunnerView`` — one runner standing under a host."""

    runner_id: str
    runner_name: str


class HostRecordResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.host.HostRecordResponse`` — a host's own record: its id, tenant, held name, and the
    runners the hub holds under it that are not retired."""

    host_id: str
    tenant_id: str
    host_name: str
    registered_at: str | None = None
    last_seen_at: str | None = None
    runners: list[HostRunnerView] = Field(default_factory=list[HostRunnerView])
    # The digest of the reported mark's icon when the hub does not hold it; always ``None`` on a read.
    mark_icon_wanted: str | None = None


class HostAddResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.host.HostAddResponse`` — the minted id and its bearer token, returned once."""

    host_id: str
    host_name: str
    token: str
    adopted: list[str] = Field(default_factory=list[str])


class RunnerIdentityView(BaseModel):
    """Mirrors ``winter_fleet.wire.runner.RunnerIdentityView`` — whom a bearer token names, and the
    tenant it was added in, read as registration reads it, and the hub's ``fleet`` flags."""

    runner_id: str
    runner_name: str
    tenant_id: str | None = None
    tenant_name: str | None = None
    fleet_flags: dict[str, bool] = Field(default_factory=dict)


class RunnerIdentityRefusal(BaseModel):
    """The legacy no-type identity refusal.
    ``reason`` is one of ``missing``/``unknown``/``revoked``/``retired``; ``runner_id`` names the
    runner a revoked or retired token was issued to."""

    reason: str
    runner_id: str | None = None


class RunnerIdentityProblem(RunnerIdentityRefusal):
    type: Literal["urn:blizzard:problem:runner-identity"]
    title: str
    detail: str
    instance: str
    status: int | None = None


class MeTenantView(BaseModel):
    """Mirrors ``winter_fleet.hub.api.me.MeTenant`` — one tenant the caller is a member of, its role there,
    and the permissions that role grants. The mock models no permission vocabulary, so the list is
    empty."""

    tenant_id: str
    name: str
    role: str
    permissions: list[str] = []


class AreaRefView(BaseModel):
    """Mirrors ``winter_fleet.wire.me.AreaRef`` — the tenant, or one project of it."""

    kind: str
    project_id: str | None = None


class RoleRefView(BaseModel):
    """Mirrors ``winter_fleet.wire.me.RoleRef``."""

    role_id: str
    name: str


class GrantRefView(BaseModel):
    """Mirrors ``winter_fleet.wire.me.GrantRef`` — one grant the caller holds, its role in its area."""

    area: AreaRefView
    role: RoleRefView


class ReachView(BaseModel):
    """Mirrors ``winter_fleet.wire.me.ReachView`` — the verbs held across the tenant and those each project adds. The
    mock models no permission vocabulary, so both are empty."""

    tenant: list[str] = []
    projects: dict[str, list[str]] = {}


class MeView(BaseModel):
    """Mirrors ``winter_fleet.hub.api.me.MeResponse`` — the caller, every tenant it may enter ordered by
    id, and the role of the tenant the request resolves (``None`` when it resolves none)."""

    user_id: str
    username: str
    display_name: str
    role: str | None
    permissions: list[str] = []
    assignable_roles: list[str] = []
    tenants: list[MeTenantView] = []
    hub_admin: bool = False
    # The hub's own `public_url` setting, which the mock has none of.
    public_url: str | None = None
    # The operator holds no grant: nobody is a member of a hub without sign-in.
    grants: list[GrantRefView] = []
    reach: ReachView = ReachView()
    # The mock answers as a hub without sign-in.
    sign_in: bool = False


class RunnerFactAck(BaseModel):
    runner_id: str
    high_water: int
    applied: list[int] = Field(default_factory=list[int])
    already_applied: list[int] = Field(default_factory=list[int])
    rejected: list[int] = Field(default_factory=list[int])
    # The subset of `rejected` refused for a chunk with no live route — the mock refuses none so.
    route_ended: list[int] = Field(default_factory=list[int])


class HostFactAck(BaseModel):
    """Mirrors ``winter_fleet.wire.facts.HostFactAck`` — the acknowledgement against the host's own high-water mark."""

    host_id: str
    high_water: int
    applied: list[int] = Field(default_factory=list[int])
    already_applied: list[int] = Field(default_factory=list[int])
    rejected: list[int] = Field(default_factory=list[int])


class TranscriptSegmentAck(BaseModel):
    """Mirrors ``winter_fleet.wire.transcript_segment.TranscriptSegmentAck``, distinct from :class:`RunnerFactAck`.
    ``capped`` lists records over the per-record or per-chunk cap, acknowledged so the mark advances past
    them; ``refused`` lists records whose epoch another runner owns, never stored, yet passed by the mark."""

    runner_id: str
    high_water: int
    applied: list[int] = Field(default_factory=list[int])
    already_applied: list[int] = Field(default_factory=list[int])
    capped: list[int] = Field(default_factory=list[int])
    refused: list[int] = Field(default_factory=list[int])


class LeaseTranscriptView(BaseModel):
    """Mirrors ``winter_fleet.wire.transcript_segment.LeaseTranscriptView``."""

    chunk_id: str
    node_id: str
    epoch: int
    truncated: bool = False
    turns: list[dict[str, object]] = Field(default_factory=list[dict[str, object]])


class WorkItemAuthorView(BaseModel):
    """Mirrors ``winter_fleet.wire.work_source.WorkItemAuthorView`` — who filed
    a hub-owned work item, legible for display."""

    kind: str
    user_id: str | None = None
    login: str | None = None
    runner_id: str | None = None
    runner_name: str | None = None
    chunk_id: str | None = None
    node_name: str | None = None


class WorkItemEntry(BaseModel):
    """One pointer's pass-through work item; ``title``/``body`` are canned,
    the mock carries no forge integration."""

    source: str
    slug: str | None = None
    ref: str
    label: str | None = None
    web_url: str | None = None
    hub_source: bool = False
    fetched_at: str
    title: str | None = None
    body: str | None = None
    comments: list[str] = Field(default_factory=list[str])
    error: str | None = None
    author: WorkItemAuthorView | None = None
    stated_priority: str | None = None


class WorkItemsView(BaseModel):
    items: list[WorkItemEntry] = Field(default_factory=list[WorkItemEntry])


class ArtifactCheckRequest(BaseModel):
    """Mirrors ``winter_fleet.wire.attachments.ArtifactCheckRequest`` — content a worker is about to stage."""

    name: str
    content: str


class ArtifactCheckResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.attachments.ArtifactCheckResponse`` — the hub's verdict on a staging offer."""

    refusal: str | None = None


class FindingView(BaseModel):
    """One garden finding — mirrors ``winter_fleet.wire.finding.FindingView``."""

    model_config = ConfigDict(populate_by_name=True)

    finding_id: str
    routine_name: str | None = None
    scope_slug: str
    class_: str = Field(alias="class")
    locus: str
    summary: str
    introduced: str | None = None
    introduced_at: str | None = None
    first_observed_at: str | None = None
    live: bool
    state: str
    note: str | None = None
    last_seen_at: str | None
    observed_count: int
    source: str = "routine"
    severity: str | None = None
    raised_by_chunk_id: str | None = None
    # How an exited finding left — ``outflow`` or ``withdrawn``; ``None`` while unexited.
    exit: str | None = None
    # The project the finding belongs to — its id, current slug and display name.
    project_id: str | None = None
    project_slug: str | None = None
    project_name: str | None = None


class AnalyticsCountView(BaseModel):
    """One grouping key and how many events fell under it — mirrors
    ``winter_fleet.wire.analytics.AnalyticsCountView``."""

    key: str
    count: int
    graph_name: str | None = None
    node_name: str | None = None


class AnalyticsCountsResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.analytics.AnalyticsCountsResponse``."""

    counts: list[AnalyticsCountView]


class AnalyticsSpendView(BaseModel):
    """One grouping key's usage/cost rollup — mirrors
    ``winter_fleet.wire.analytics.AnalyticsSpendView``."""

    key: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_create_tokens: int
    cost_usd: float
    cost_partial: bool
    graph_name: str | None = None
    node_name: str | None = None


class AnalyticsSpendResponse(BaseModel):
    """Mirrors ``winter_fleet.wire.analytics.AnalyticsSpendResponse``."""

    spend: list[AnalyticsSpendView]


class ScopeView(BaseModel):
    """A scope in the deployment's vocabulary — mirrors ``winter_fleet.wire.scope.ScopeView``,
    served worker-facing by ``GET /api/fleet/scopes``."""

    slug: str
    description: str
    created_at: str
    retired: bool = False
    revision: int | None = None


class GardenProposalClosureView(BaseModel):
    """How a garden proposal closed — mirrors
    ``winter_fleet.wire.garden_proposal.GardenProposalClosureView``."""

    closure: GardenProposalClosureKind
    reason: str | None
    closed_by: str
    closed_at: str
    item_outcome: GardenProposalItemOutcome | None
    source: str | None
    ref: str | None


class GardenProposalView(BaseModel):
    """One garden proposal — mirrors ``winter_fleet.wire.garden_proposal.GardenProposalView``,
    its closure carried alongside it once one exists."""

    model_config = ConfigDict(populate_by_name=True)

    proposal_id: str
    origin: GardenProposalOrigin
    routine_name: str | None
    created_by: str | None = None
    class_: str = Field(alias="class")
    title: str
    body: str
    findings: list[str]
    created_at: str
    closure: GardenProposalClosureView | None = None
    # The project the proposal belongs to — its id, current slug and display name.
    project_id: str | None = None
    project_slug: str | None = None
    project_name: str | None = None


class GardenProposalsPageView(BaseModel):
    """One keyset page of a routine's garden proposals — mirrors
    ``winter_fleet.wire.garden_proposal.GardenProposalsPageView``; ``next_cursor`` is ``None``
    exactly on the last page."""

    proposals: list[GardenProposalView] = []
    next_cursor: str | None = None


class SignInConfirmation(BaseModel):
    """Mirrors the real hub's sign-in confirmation — the person's name, the built-in role a released runner reads
    (``guest`` for a role the tenant defined), and the verbs they hold at the tenant, sorted."""

    username: str
    role: Literal["guest", "contributor", "admin"]
    verbs: list[str]
