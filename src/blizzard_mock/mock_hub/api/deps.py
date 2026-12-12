"""Shared FastAPI dependencies and request bodies for the mock-hub routers.

The composition root stashes the wired ``MockHubService`` and lever store on ``app.state``;
routers reach them through these dependencies (``bzh:dependency-injection``). Request bodies
name only the fields the mock reads, except ``MirroredWireBody`` subclasses, which mirror
field-for-field including required-ness."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints

from blizzard_mock.mock_hub.domain.capture import ICaptureStore
from blizzard_mock.mock_hub.domain.service import (
    TENANT_HEADER,
    ForeignTenantNamed,
    HostRetiredError,
    MockHubService,
    NoSuchTenant,
    RunnerRetired,
    TenantRequired,
    UnresolvableHost,
    UnresolvableRunner,
)


def get_service(request: Request) -> MockHubService:
    service: MockHubService = request.app.state.service
    return service


def presented_bearer(request: Request) -> str | None:
    """The bearer token an ``Authorization: Bearer <token>`` header presents, else ``None``."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


class DependencyRefusal(HTTPException):
    def __init__(self, status: int, detail: object, kind: str, title: str) -> None:
        super().__init__(status_code=status, detail=detail)
        self.kind = kind
        self.title = title


def authentication_refusal(detail: str) -> DependencyRefusal:
    if detail == "missing or malformed Authorization header":
        return DependencyRefusal(401, detail, "authentication-required", "Authentication required")
    if detail == "bearer token has been revoked":
        return DependencyRefusal(401, detail, "authentication-revoked", "Authentication revoked")
    return DependencyRefusal(401, detail, "authentication-unresolved", "Authentication unresolved")


def get_principal(request: Request, service: Annotated[MockHubService, Depends(get_service)]) -> str:
    """The calling runner's id, resolved from its bearer token — the one identity a fleet call
    carries. A missing, revoked or unknown token is refused ``401`` before any handler runs, as
    the real fleet router's gate does; a body ``runner_id`` is never read."""
    try:
        return service.principal(presented_bearer(request))
    except UnresolvableRunner as exc:
        raise authentication_refusal(str(exc)) from exc


def require_active_runner(
    runner_id: Annotated[str, Depends(get_principal)], service: Annotated[MockHubService, Depends(get_service)]
) -> None:
    try:
        service.refuse_retired_runner(runner_id, action="fleet call")
    except RunnerRetired as exc:
        raise DependencyRefusal(403, str(exc), "runner-retired", "Runner retired") from exc


def get_host_principal(request: Request, service: Annotated[MockHubService, Depends(get_service)]) -> str:
    """The calling host's id, resolved from its bearer token — the one identity a host call carries. A missing,
    revoked or unknown token is refused ``401`` and a retired host's ``403``, before any handler runs, as the real
    host gate does; a runner's token resolves no host."""
    try:
        return service.host_principal(presented_bearer(request))
    except UnresolvableHost as exc:
        raise authentication_refusal(str(exc)) from exc
    except HostRetiredError as exc:
        raise DependencyRefusal(403, str(exc), "host-retired", "Host retired") from exc


def named_tenant(request: Request) -> str | None:
    """The tenant id an ``X-Blizzard-Tenant`` header names, else ``None``."""
    return request.headers.get(TENANT_HEADER) or None


def fleet_tenant_bound(
    request: Request,
    runner_id: Annotated[str, Depends(get_principal)],
    service: Annotated[MockHubService, Depends(get_service)],
) -> None:
    """A fleet router dependency after :func:`get_principal`: the runner token decides the call's
    tenant, so an ``X-Blizzard-Tenant`` naming another one is refused ``400``, as the real hub's
    resolution does; one naming the token's own tenant is accepted."""
    try:
        service.refuse_foreign_tenant(runner_id, named_tenant(request))
    except ForeignTenantNamed as exc:
        raise DependencyRefusal(400, str(exc), "tenant-credential-mismatch", "Tenant credential mismatch") from exc


def host_tenant_bound(
    request: Request,
    host_id: Annotated[str, Depends(get_host_principal)],
    service: Annotated[MockHubService, Depends(get_service)],
) -> None:
    """A host router dependency after :func:`get_host_principal`: the host token decides the call's tenant, so an
    ``X-Blizzard-Tenant`` naming another one is refused ``400``."""
    try:
        service.refuse_foreign_host_tenant(host_id, named_tenant(request))
    except ForeignTenantNamed as exc:
        raise DependencyRefusal(400, str(exc), "tenant-credential-mismatch", "Tenant credential mismatch") from exc


def get_tenant(request: Request, service: Annotated[MockHubService, Depends(get_service)]) -> str:
    """The tenant an operator call acts in — the one ``X-Blizzard-Tenant`` names (``404`` for an id
    no tenant holds, the real hub's one body for unknown and unenterable), else the hub's only
    tenant (``409 tenant_required`` when it holds several). The mock's operator is a member of
    every tenant, as the real hub's implicit operator is."""
    try:
        return service.tenant_named(named_tenant(request))
    except NoSuchTenant as exc:
        raise DependencyRefusal(404, str(exc), "tenant-not-found", "Tenant not found") from exc
    except TenantRequired as exc:
        raise DependencyRefusal(
            409, {"code": "tenant_required", "message": str(exc)}, "tenant-required", "Tenant required"
        ) from exc


def host_bootstrap_tenant(request: Request, service: Annotated[MockHubService, Depends(get_service)]) -> str:
    runner_id, host_tenant = service.bootstrap_credential(presented_bearer(request))
    if runner_id is not None:
        raise DependencyRefusal(
            403,
            f"runner token for {runner_id!r} is not valid on an operator verb",
            "runner-credential-forbidden",
            "Runner credential forbidden",
        )
    if host_tenant is not None:
        named = named_tenant(request)
        if named is not None and named != host_tenant:
            raise DependencyRefusal(
                400,
                "X-Blizzard-Tenant names a tenant other than the presented credential's",
                "tenant-credential-mismatch",
                "Tenant credential mismatch",
            )
        raise DependencyRefusal(
            403,
            "a machine credential is not valid here",
            "machine-credential-forbidden",
            "Machine credential forbidden",
        )
    return get_tenant(request, service)


def get_captured(request: Request) -> ICaptureStore:
    captured: ICaptureStore = request.app.state.captured
    return captured


class MirroredWireBody(BaseModel):
    """Marker base for a request body meant to mirror a real wire schema field-for-field
    (`bzh:wire-change-extends-mock`) — lets ``test_wire_parity.py`` discover the full set
    of intended mirrors mechanically, the request-body counterpart to the
    response-model mirror module's own module-membership scan."""


class RunnerCapabilityBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.runner.RunnerCapability`` field-for-field — the one nested
    shape inside ``RunnerRegistrationBody`` promoted to a checked mirror, since a silent
    rename there would otherwise round-trip as a dropped field rather than failing the
    tier. ``RunnerRegistrationBody`` itself stays the mock's usual unchecked body."""

    harness_id: str
    version: str | None = None
    tiers: list[str] = Field(default_factory=list[str])
    supported_models: list[str] = Field(default_factory=list[str])
    default: bool = False
    available: bool = True


class RunnerSubscriptionDeclarationBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.runner.RunnerSubscriptionDeclaration`` field-for-field —
    the roster element inside ``RunnerRegistrationBody``, promoted to a checked mirror
    the same way :class:`RunnerCapabilityBody` is."""

    slug: str
    name: str
    provider: str


class QueuePeekBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.queue.QueuePeekRequest`` field-for-field. ``capabilities``
    reuses :class:`RunnerCapabilityBody` for its element shape. Carries no ``runner_id``
    — the verb answers for the bearer token's principal alone."""

    capabilities: list[RunnerCapabilityBody] = Field(default_factory=list[RunnerCapabilityBody])
    policy: str = "pass-over"
    # Narrows the peek to these projects and scopes ``hold`` per project.
    projects: list[str] | None = None
    # The runner prepares environments at the repository targets the peek names.
    repository_targets: bool = False
    shell_checks: bool = False
    shell_only: bool = False


class ClaimedRepositoryTargetBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.route.ClaimedRepositoryTarget`` field-for-field."""

    repository_id: str
    base_branch: str
    history: str | None = None


class RouteClaimBody(MirroredWireBody):
    shell_checks: bool = False
    chunk_id: str
    workspace_id: str = "workspace-mock"
    environment_ids: list[str] = Field(default_factory=list[str])
    repository_targets: list[ClaimedRepositoryTargetBody] | None = None


class ArtifactCheckBody(MirroredWireBody):
    name: str
    content: str


class PlanRequest(MirroredWireBody):
    route_token: str = Field(repr=False, min_length=1)
    lease_id: str = Field(min_length=1)
    epoch: int
    from_node_id: str


class CompletionBody(MirroredWireBody):
    route_token: str | None = None
    lease_id: str | None = None
    decision_id: str | None = None
    choice: str
    reason: str | None = Field(default=None, max_length=2000)
    reason_truncated: bool = False
    epoch: int
    from_node_id: str
    check_results: list[dict[str, object]] = Field(default_factory=list[dict[str, object]])
    artifacts: list[dict[str, object]] = Field(default_factory=list[dict[str, object]])


class ReleaseBody(BaseModel):
    epoch: int
    route_token: str | None = None
    reason: str


class ThrottleReleaseBody(MirroredWireBody):
    epoch: int
    route_id: str
    route_token: str


class IncompleteBindingReleaseBody(MirroredWireBody):
    kind: Literal["incomplete-binding"] = "incomplete-binding"
    epoch: int
    route_token: str
    route_id: str
    workspace_id: str
    environment_ids: list[str]
    local_environment_ids: list[str]
    local_workspace_ids: list[str | None]


class ActiveDormantReleaseBody(MirroredWireBody):
    kind: Literal["active-dormant"]
    epoch: int
    route_id: str
    workspace_id: str
    environment_ids: list[str]


class DecisionBody(BaseModel):
    from_node_id: str
    epoch: int
    check_results: list[dict[str, object]] = Field(default_factory=list[dict[str, object]])
    artifacts: list[dict[str, object]] = Field(default_factory=list[dict[str, object]])


class RunnerBindingBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.runner.RunnerBinding`` field-for-field."""

    project: str
    workspace_id: str


class RunnerDecliningBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.runner.RunnerDeclining`` field-for-field — one throttle saying no."""

    lever: str
    detail: str
    subscription: str | None = None
    until: datetime | None = None


class RunnerRegistrationBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.runner.RunnerRegistrationRequest`` field-for-field. It carries
    no identity — the bearer token names the runner — only the ``name`` it declares, which a
    blank or absent value leaves as the hub holds it."""

    name: str | None = None
    shell_checks: bool = False
    workspace_id: str = "workspace-mock"
    # The runner's configured environment-pool size — None when it reports none.
    env_capacity: int | None = None
    # The runner's optional federation identity — round-tripped
    # into `MockHubService.register`, mirroring the real hub.
    url: str | None = None
    redirect_uris: list[str] = Field(default_factory=list[str])
    # The runner's capability snapshot — every harness/tier it can execute right now.
    capabilities: list[RunnerCapabilityBody] = Field(default_factory=list[RunnerCapabilityBody])
    # The runner's declared subscription roster — kept distinct from an absent one.
    subscriptions: list[RunnerSubscriptionDeclarationBody] | None = None
    # The node names the runner holds for a human decision — reported, never enforced.
    gates: list[str] = Field(default_factory=list[str])
    # The projects the runner serves, by id or slug — ``None`` keeps the declaration the hub holds.
    projects: list[str] | None = None
    # The projects it serves through its host's workspaces; sent, they replace ``projects`` as the declaration.
    bindings: list[RunnerBindingBody] | None = None
    # The host subscription slug every binding spends.
    subscription: str | None = None
    # The agents the runner runs at once, shared by every binding; ``None`` from a runner that predates it.
    agents: int | None = Field(default=None, gt=0)
    version: str | None = None
    # The throttles saying no — ``None`` from a runner that predates the report, ``[]`` when none is.
    declining: list[RunnerDecliningBody] | None = None


class RunnerFactBody(BaseModel):
    seq: int = 0
    kind: str = ""
    payload: dict[str, object] = Field(default_factory=dict)


class RunnerFactBatchBody(BaseModel):
    facts: list[RunnerFactBody] = Field(default_factory=list[RunnerFactBody])


class HostFactBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.facts.RunnerFact`` field-for-field — one buffered fact on a host's lane, whose item shape
    is the runner lane's."""

    seq: int
    kind: str
    payload: dict[str, object] = Field(default_factory=dict)


class HostFactBatchBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.facts.HostFactBatch`` field-for-field — a host's push, ordered by seq."""

    facts: list[HostFactBody]


class ToolCallSegmentBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.transcript_segment.ToolCallSegmentView`` field-for-field,
    required-ness included, so a real field rename fails `service-test` rather than
    shipping green. ``input_truncated`` mirrors the real view's own default instead."""

    name: str
    input: dict[str, object]
    input_unparsed: str | None
    input_shape: str
    tool_use_id: str | None
    output: str | None
    output_truncated: bool
    input_truncated: bool = False
    output_patch: bool = False


class SidechainSegmentBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.transcript_segment.SidechainSegmentView`` field-for-field,
    including required-ness."""

    agent_id: str | None
    agent_type: str | None
    link: str
    turns: list[TurnSegmentBody]
    parent_tool_use_id: str | None = None


class TurnSegmentBody(MirroredWireBody):
    """Mirrors ``TurnSegmentView`` field-for-field, including required-ness — the mock
    still never *interprets* turn content, but a typed, non-defaulted shape here fails
    validation on a real field rename or drop instead of silently passing through as an
    untyped dict or a filled-in default."""

    index: int
    kind: str
    timestamp: str | None
    text: str
    tool: ToolCallSegmentBody | None
    thinking_redacted: bool
    sidechain: SidechainSegmentBody | None
    truncated: bool


SidechainSegmentBody.model_rebuild()


class TranscriptSegmentRecordBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.transcript_segment.TranscriptSegmentRecord``
    field-for-field, including required-ness — as exposed to a silent rename as the turn
    bodies above, bar ``record_truncated``, which the real model defaults too."""

    seq: int
    segment_id: str
    chunk_id: str
    node_id: str
    epoch: int
    spawn_generation: int
    turn_range_start: int
    turn_range_end: int
    final: bool
    harness_id: str | None = None
    normalizer_version: str
    harness_version: str | None
    model: str | None = None
    effort: str | None = None
    spawn_cwd: str | None = None
    record_truncated: bool = False
    supersedes: str | None = None
    turns: list[TurnSegmentBody]


class TranscriptSegmentBatchBody(MirroredWireBody):
    records: list[TranscriptSegmentRecordBody] = Field(default_factory=list[TranscriptSegmentRecordBody])


class RunnerAddBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.runner.RunnerAddRequest`` field-for-field — stripped, and a blank
    name refused ``422``."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    # The projects the runner is added serving, by id or slug — ``None`` serves the tenant's only project.
    projects: list[str] | None = None
    # The host the runner is added under; an unknown or retired one refuses the add.
    host_id: str | None = None


class HostWorkspaceBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.host.HostWorkspace`` field-for-field — one workspace a host reports."""

    workspace_id: str
    env_capacity: int | None = None
    claim_limit: int = 1


class HostReportBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.host.HostReportRequest`` field-for-field — what the calling host reports about itself.
    ``workspaces`` and ``subscriptions`` replace what the hub holds, whole."""

    name: str | None = None
    url: str | None = None
    redirect_uris: list[str] = Field(default_factory=list[str])
    urls: list[str] | None = None
    workspaces: list[HostWorkspaceBody] = Field(default_factory=list[HostWorkspaceBody])
    subscriptions: list[RunnerSubscriptionDeclarationBody] = Field(
        default_factory=list[RunnerSubscriptionDeclarationBody]
    )
    version: str | None = None


class HostRunnerAddBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.host.HostRunnerAddRequest`` field-for-field — a runner added under the calling host."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    projects: list[str] | None = None


class HostAddBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.host.HostAddRequest`` field-for-field — stripped, and a blank name refused ``422``."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    adopt: list[str] = Field(default_factory=list[str])


class RunnerRetireBody(MirroredWireBody):
    """Mirrors ``blizzard.wire.runner.RunnerRetireRequest`` field-for-field — whether to ``force``."""

    force: bool = False


class RunnerSeedControlBody(BaseModel):
    """``POST /_seed/runners`` — test-control only; adds a runner never connected, as
    ``POST /api/runners`` does, but may pin its id and token so a scenario can name both."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = "runner-mock"
    runner_id: str | None = None
    token: str | None = None
    # The tenant the runner is added in — the hub's first tenant when omitted.
    tenant_id: str | None = None
    # The projects it is added serving, resolved as ``POST /api/runners`` resolves them.
    projects: list[str] | None = None


class ProjectSeedControlBody(BaseModel):
    """``POST /_seed/projects`` — test-control only; creates a project in a tenant (the hub's first tenant when
    none is named), minting its ``proj_`` id unless a scenario pins one."""

    slug: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    tenant_id: str | None = None
    project_id: str | None = None


class RunnerProjectsControlBody(BaseModel):
    """``PUT /_seed/runners/{runner_id}/projects`` — test-control only; replaces the runner's served
    declaration as a registration declaring ``projects`` does, without the registration."""

    projects: list[str]


class TenantSeedControlBody(BaseModel):
    """``POST /_seed/tenants`` — test-control only; creates a tenant, minting its ``ten_`` id
    unless a scenario pins one."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    tenant_id: str | None = None


class TenantRenameControlBody(BaseModel):
    """``PATCH /_seed/tenants/{tenant_id}`` — test-control only; renames a tenant, as the hub
    administrator's rename does."""

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class RunnerRetireControlBody(BaseModel):
    """``POST /_seed/runners/{runner_id}/retire`` — test-control only; plays the operator's
    retire verb, which revokes the runner's token in the same pass."""

    by: str = "operator"


class AnswerControlBody(BaseModel):
    """``POST /_seed/answer`` — test-control only; plays the operator's answer so a
    scenario can make the runner's poll return ``answered=True`` without a real
    operator surface (the fleet mirror carries no board-facing answer route)."""

    question_id: str
    answer: str
    answered_by: str = "operator"


class StopControlBody(BaseModel):
    """``POST /_seed/stop`` — test-control only; plays the operator's stop verb so a
    scenario can drive a seeded chunk to ``stopped`` (the fleet mirror carries no
    board-facing stop route)."""

    chunk_id: str
