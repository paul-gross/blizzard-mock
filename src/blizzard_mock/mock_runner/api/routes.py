"""The mock runner's control surface — its own HTTP API.

Two families: the served surface (``/api/health``, ``/api/ready``), and the
drive plane (``/_drive/*``) a test POSTs to so the driver performs a
runner-role call against the hub. Controllers hold only ``MockRunnerService``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from blizzard_mock.levers import Lever, LeverParams
from blizzard_mock.mock_runner.domain.levers import CATALOG, RunnerLever
from blizzard_mock.mock_runner.domain.models import (
    AskBody,
    CheckPlanBody,
    ChunkQueryBody,
    ChunkStatusesQueryBody,
    ClaimBody,
    ClaimNextBody,
    CompleteBody,
    DecideBody,
    DeclareGitCommitBody,
    EscalateBody,
    GitCommitDeclarationBody,
    LeaseQueryBody,
    PauseBody,
    PeekMatchedBody,
    PollAnswerBody,
    PushTranscriptBody,
    RecoveryRekeyBody,
    RegisterBody,
    ReleaseActiveDormantBody,
    ReleaseIncompleteBindingBody,
    ReleaseThrottledBody,
    ReportEventBody,
    ReportExternalUsageBody,
    ReportExternalUsageMissBody,
    ResumeBody,
)
from blizzard_mock.mock_runner.domain.service import MockRunnerService

api_router = APIRouter(prefix="/api", tags=["runner"])
drive_router = APIRouter(prefix="/_drive", tags=["control"])
levers_router = APIRouter(prefix="/_levers", tags=["control"])


def get_service(request: Request) -> MockRunnerService:
    service: MockRunnerService = request.app.state.service
    return service


@api_router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@api_router.get("/ready")
def ready() -> dict[str, bool]:
    return {"ready": True}


@api_router.post("/leases/{lease_id}/git-commits")
def record_git_commit_declaration(
    lease_id: str, body: GitCommitDeclarationBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    """The mock's served counterpart to the real runner's ``POST /api/leases/{lease_id}/
    git-commits`` — no lease-token auth here (the mock runner holds
    no lease-token store), a lease-scoped local write only, exactly wire-shape-compatible
    with the real route."""
    return service.declare_git_commit(
        lease_id, forge=body.forge, repo=body.repo, branch=body.branch, commit=body.commit
    )


#: A module-level singleton, not a call in the route's own argument default (`B008`).
_NO_CAPABILITIES = RegisterBody()


@drive_router.post("/register")
def drive_register(
    service: Annotated[MockRunnerService, Depends(get_service)], body: RegisterBody = _NO_CAPABILITIES
) -> dict[str, Any]:
    return service.register(
        capabilities=body.capabilities,
        subscriptions=body.subscriptions,
        declining=body.declining,
        shell_checks=body.shell_checks,
    )


@drive_router.post("/peek")
def drive_peek(service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.peek()


@drive_router.post("/peek-matched")
def drive_peek_matched(
    body: PeekMatchedBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.peek_matched(
        capabilities=body.capabilities,
        policy=body.policy,
        enrolled=body.enrolled,
        shell_checks=body.shell_checks,
        shell_only=body.shell_only,
    )


@drive_router.post("/claim")
def drive_claim(body: ClaimBody, service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.claim(body.chunk_id, body.environment_ids, shell_checks=body.shell_checks)


@drive_router.post("/claim-next")
def drive_claim_next(
    body: ClaimNextBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.claim_next(body.environment_ids, strict=body.strict)


@drive_router.post("/release-incomplete-binding")
def drive_release_incomplete_binding(
    body: ReleaseIncompleteBindingBody | ReleaseActiveDormantBody,
    service: Annotated[MockRunnerService, Depends(get_service)],
) -> dict[str, Any]:
    return service.release_incomplete_binding(body.chunk_id, body.model_dump(exclude={"chunk_id"}))


@drive_router.post("/release-throttled")
def drive_release_throttled(
    body: ReleaseThrottledBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.release_throttled(body.chunk_id, body.model_dump(exclude={"chunk_id"}))


@drive_router.post("/rekey-for-recovery")
def drive_rekey_for_recovery(
    body: RecoveryRekeyBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.rekey_for_recovery(chunk_id=body.chunk_id, route_id=body.route_id)


@drive_router.post("/check-plan")
def drive_check_plan(
    body: CheckPlanBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.check_plan(body.chunk_id, body.model_dump(exclude={"chunk_id"}, exclude_unset=True))


@drive_router.post("/complete")
def drive_complete(body: CompleteBody, service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.complete(
        body.chunk_id,
        choice=body.choice,
        reason=body.reason,
        reason_truncated=body.reason_truncated,
        artifacts=body.artifacts,
        check_results=body.check_results,
    )


@drive_router.post("/get-chunk")
def drive_get_chunk(
    body: ChunkQueryBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.get_chunk(body.chunk_id)


@drive_router.post("/chunk-statuses")
def drive_chunk_statuses(
    body: ChunkStatusesQueryBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.chunk_statuses(body.chunk_ids)


@drive_router.post("/declare-git-commit")
def drive_declare_git_commit(
    body: DeclareGitCommitBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    """Drive a git-commit declaration directly against the mock's local store — the
    produces-kind analogue of ``CompleteBody.artifacts``, so a service test
    can set declaration state without a raw client to the served lease-scoped route."""
    return service.declare_git_commit(
        body.lease_id, forge=body.forge, repo=body.repo, branch=body.branch, commit=body.commit
    )


@drive_router.post("/get-git-commits")
def drive_get_git_commits(
    body: LeaseQueryBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return {"declarations": service.git_commits_for_lease(body.lease_id)}


@drive_router.post("/reset")
def drive_reset(service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, bool]:
    service.reset()
    return {"reset": True}


@drive_router.post("/escalate")
def drive_escalate(body: EscalateBody, service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.escalate(
        body.chunk_id,
        takeover_command=body.takeover_command,
        wrapped_takeover_command=body.wrapped_takeover_command,
        cause=body.cause,
        detail=body.detail,
    )


@drive_router.post("/decide")
def drive_decide(body: DecideBody, service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.decide(body.chunk_id, body.choice)


@drive_router.post("/ask")
def drive_ask(body: AskBody, service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.ask(body.chunk_id, question=body.question, options=body.options, harness_id=body.harness_id)


@drive_router.post("/report-event")
def drive_report_event(
    body: ReportEventBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.report_event(
        severity=body.severity,
        kind=body.kind,
        message=body.message,
        chunk_id=body.chunk_id,
        lease_id=body.lease_id,
        node_name=body.node_name,
        detail=body.detail,
    )


@drive_router.post("/report-external-usage")
def drive_report_external_usage(
    body: ReportExternalUsageBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.report_external_usage(
        slug=body.pushed_slug(), sampled_at=body.sampled_at, windows=body.windows, name=body.name
    )


@drive_router.post("/report-external-usage-miss")
def drive_report_external_usage_miss(
    body: ReportExternalUsageMissBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.report_external_usage_miss(
        slug=body.pushed_slug(), missed_at=body.missed_at, reason=body.reason, name=body.name
    )


@drive_router.post("/poll-answer")
def drive_poll_answer(
    body: PollAnswerBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.poll_answer(body.question_id)


@drive_router.post("/push-transcript")
def drive_push_transcript(
    body: PushTranscriptBody, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    return service.push_transcript(
        body.chunk_id,
        segment_id=body.segment_id,
        turns=body.turns,
        final=body.final,
        record_truncated=body.record_truncated,
        harness_id=body.harness_id,
    )


@drive_router.post("/pause")
def drive_pause(body: PauseBody, service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.pause(body.by, body.reason)


@drive_router.post("/resume")
def drive_resume(body: ResumeBody, service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return service.resume(body.by)


@levers_router.get("")
def list_levers(service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, Any]:
    return {
        "catalog": CATALOG,
        "levers": sorted(k.value for k in RunnerLever),
        "active": [lever.model_dump() for lever in service.levers.active()],
    }


@levers_router.post("/reset")
def reset_levers(service: Annotated[MockRunnerService, Depends(get_service)]) -> dict[str, bool]:
    service.levers.clear_all()
    return {"cleared": True}


@levers_router.post("/{kind}")
def arm_lever(
    kind: str, params: LeverParams, service: Annotated[MockRunnerService, Depends(get_service)]
) -> dict[str, Any]:
    valid = {k.value for k in RunnerLever}
    if kind not in valid:
        return {"error": f"unknown lever {kind!r}", "levers": sorted(valid)}
    lever = Lever(kind=kind, chunk_id=params.chunk_id, remaining=params.remaining, payload=params.payload)
    service.levers.arm(lever)
    return {"armed": lever.model_dump()}


@levers_router.delete("/{kind}")
def clear_lever(
    kind: str, service: Annotated[MockRunnerService, Depends(get_service)], chunk_id: str | None = None
) -> dict[str, Any]:
    service.levers.clear(kind, chunk_id)
    return {"cleared": kind, "chunk_id": chunk_id}
