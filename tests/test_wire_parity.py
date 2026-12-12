"""Mirror-vs-real wire parity, checked mechanically against the sibling ``blizzard``.

The mock hub's response models and its runner-fact vocabulary mirror a wire surface this
repo cannot import. Both are compared here against the committed hub OpenAPI and the
committed fact-kind constants, so a real-side wire change that outruns the mirror fails a
mock-side gate. ``mock-opencode``'s facade wire is checked the same way, but
against code rather than a schema document: its actual stdout is fed through blizzard's own
production ``blizzard.runner.harness.opencode.shapes.parse_run_jsonl``, since a facade whose event stream the
real parser rejects is a mock nothing downstream can trust.

The sibling worktree is a hard requirement for every test here that reads it, not a skip: an
unresolvable ``blizzard`` refuses a green rather than reporting parity it never checked.
``$BLIZZARD_SOURCE`` overrides the default sibling path, as ``--context-root`` and
``$BLIZZARD_MOCK_WINTER_SOURCE`` do for the neighbouring cross-repo tools.
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic import BaseModel

import blizzard_mock.mock_hub.domain.wire as mirror
from blizzard_mock.mock_data.domain.hub.event_seed import (
    EXPORT_EVENT_KINDS,
    HUB_EVENT_KINDS,
    PROJECTED_EVENT_KINDS,
)
from blizzard_mock.mock_data.domain.seeding import HUB_GLOBAL_TABLES
from blizzard_mock.mock_hub.api import deps
from blizzard_mock.mock_hub.domain import service as hub_service
from blizzard_mock.mock_hub.domain import state as hub_state
from blizzard_mock.mock_hub.domain.models import ChunkSpec, ChunkState, TransitionRecord
from blizzard_mock.mock_runner.domain import gateway as runner_gateway
from blizzard_mock.mock_runner.domain import service as runner_service

#: Every test but two reads the sibling ``blizzard`` checkout; CI deselects the marker
#: (`mise run test -- -m "not needs_blizzard"`) since a standalone checkout has no sibling.
needs_blizzard = pytest.mark.needs_blizzard

_BLIZZARD = Path(os.environ.get("BLIZZARD_SOURCE") or Path(__file__).resolve().parents[2] / "blizzard")
_HUB_SPEC = _BLIZZARD / "openapi" / "hub.openapi.json"
_FACT_KINDS_SOURCE = _BLIZZARD / "src" / "blizzard" / "foundation" / "fact_kinds.py"
_EVENT_LOG_SOURCE = _BLIZZARD / "src" / "blizzard" / "foundation" / "event_log.py"
_HUB_EVENTS_SOURCE = _BLIZZARD / "src" / "blizzard" / "hub" / "domain" / "observability" / "hub_events.py"
_HUB_SCHEMA_SOURCE = _BLIZZARD / "src" / "blizzard" / "hub" / "store" / "schema.py"
_CHUNK_MODEL_SOURCE = _BLIZZARD / "src" / "blizzard" / "hub" / "domain" / "chunk" / "model.py"
_CLAIM_DENIALS_SOURCE = _BLIZZARD / "src" / "blizzard" / "foundation" / "claim_denials.py"


@needs_blizzard
def test_recovery_rekey_endpoint_matches_real_route_and_query() -> None:
    from blizzard_mock.mock_hub.app import create_app

    module = ast.parse(_sibling(_BLIZZARD / "src/blizzard/hub/api/fleet.py"))
    real = next(
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "rekey_route_token_for_recovery"
    )
    assert any(
        isinstance(decorator, ast.Call)
        and decorator.args
        and isinstance(decorator.args[0], ast.Constant)
        and decorator.args[0].value == "/chunks/{chunk_id}/route-token/recovery"
        for decorator in real.decorator_list
    )
    route_id = next(arg for arg in real.args.args if arg.arg == "route_id")
    assert isinstance(route_id.annotation, ast.Name) and route_id.annotation.id == "str"
    operation = create_app().openapi()["paths"]["/api/fleet/chunks/{chunk_id}/route-token/recovery"]["post"]
    query = next(p for p in operation["parameters"] if p["name"] == "route_id")
    assert query["in"] == "query" and query["required"] and query["schema"]["type"] == "string"


@needs_blizzard
def test_reason_wire_fields_match_real_models() -> None:
    for relative, class_name, model in (
        ("src/blizzard/wire/completion.py", "CompletionSubmission", deps.CompletionBody),
        ("src/blizzard/wire/chunk.py", "TransitionView", TransitionRecord),
    ):
        module = ast.parse(_sibling(_BLIZZARD / relative))
        cls = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == class_name)
        names = {
            node.target.id for node in cls.body if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
        }
        assert "reason" in names
        assert "reason" in model.model_fields
        if class_name == "CompletionSubmission":
            assert "reason_truncated" in names
            assert model.model_fields["reason_truncated"].default is False


def _sibling(path: Path) -> str:
    """Read a file from the sibling ``blizzard`` worktree, or fail naming why — the one
    place either sibling-reading test resolves it, so neither can raise a bare traceback."""
    assert path.is_file(), (
        f"no sibling blizzard worktree at {_BLIZZARD} (expected {path}) — parity is unverifiable, "
        f"not green; set $BLIZZARD_SOURCE if it lives elsewhere"
    )
    return path.read_text()


#: Runs under blizzard's own interpreter: reads the facade's stdout on stdin, parses it with
#: the production ``parse_run_jsonl``, and prints one JSON object per event — or, when the parser
#: refuses the stream, one object naming the error class and its message.
_PARSER_DRIVER = """
import json, sys
from blizzard.runner.harness.opencode.shapes import OpenCodeShapeError, parse_run_jsonl

def part(p):
    if p is None:
        return None
    state = p.state
    return {
        "tool": p.tool,
        "call_id": p.call_id,
        "state": None if state is None else {"status": state.status, "error": state.error},
    }

def error(e):
    return None if e is None else {"name": e.name, "message": e.message, "status_code": e.status_code}

def permission(p):
    return None if p is None else {"id": p.id, "permission": p.permission, "patterns": list(p.patterns)}

try:
    events = parse_run_jsonl(sys.stdin.read())
except OpenCodeShapeError as exc:
    print(json.dumps({"refused": type(exc).__name__, "message": str(exc)}))
else:
    for event in events:
        print(json.dumps({
            "type": event.type,
            "session_id": event.session_id,
            "part": part(event.part),
            "error": error(event.error),
            "permission": permission(event.permission),
        }))
"""


def _parse_through_blizzard(stdout: str) -> list[dict[str, Any]]:
    """Feed ``stdout`` to blizzard's real ``parse_run_jsonl`` in a subprocess of blizzard's own
    virtual environment; return one dict per parsed event, or a single ``{"refused": ...}``
    dict when the parser refuses the stream. Nothing of blizzard's is imported in this process."""
    python = _BLIZZARD.resolve() / ".venv" / "bin" / "python"
    assert python.is_file(), (
        f"no blizzard virtual environment at {python} — parity is unverifiable, not green; "
        f"run `uv sync` in {_BLIZZARD} or set $BLIZZARD_SOURCE"
    )
    proc = subprocess.run([str(python), "-c", _PARSER_DRIVER], input=stdout, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return [json.loads(line) for line in proc.stdout.splitlines()]


def _assert_refused(parsed: list[dict[str, Any]]) -> None:
    assert len(parsed) == 1 and parsed[0].get("refused") == "OpenCodeShapeError", parsed


def _run_mock_opencode(cwd: Path, env: Mapping[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    """One real ``mock-opencode`` invocation, run exactly as the runner adapter would spawn
    it — the module entry point, not a hand-rendered stand-in for its output."""
    return subprocess.run(
        [sys.executable, "-m", "blizzard_mock.harness.facades.opencode", *args],
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
    )


@needs_blizzard
def test_mock_opencode_fresh_turn_parses_through_the_real_run_jsonl_parser(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """A fresh mint's actual stdout must parse cleanly through blizzard's own
    production parser, and its root session id must be server-assigned — the caller
    supplied no ``--session`` at all, exactly as the real fresh-session handshake
    requires (execution spec, "Fresh-session handshake")."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(cwd, env, "run", "verdict('approve', 'looks good')")
    assert proc.returncode == 0, proc.stderr

    events = _parse_through_blizzard(proc.stdout)

    assert events
    assert events[0]["session_id"]  # server-assigned; never a caller-supplied hint


@needs_blizzard
def test_mock_opencode_resume_parses_through_the_real_run_jsonl_parser(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """A resume never re-mints: it keeps the session id the caller learned off the fresh
    mint's own first record, and its stdout still parses cleanly through the real parser."""
    cwd, env = fenced_repo
    first = _run_mock_opencode(cwd, env, "run", "ask('proceed?', ['yes', 'no'])")
    assert first.returncode == 0, first.stderr
    session_id = _parse_through_blizzard(first.stdout)[0]["session_id"]

    second = _run_mock_opencode(
        cwd, env, "run", "--session", session_id, "--variant", "high", "--auto", "verdict('pass', 'resumed')"
    )
    assert second.returncode == 0, second.stderr

    events = _parse_through_blizzard(second.stdout)

    assert events
    assert events[0]["session_id"] == session_id


@needs_blizzard
def test_mock_opencode_error_turn_parses_through_the_real_run_jsonl_parser(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """A crashed turn's stdout still parses cleanly, carrying an explicit session error the
    real adapter's ``_session_error`` reads back — never a step-finish, since the turn never
    produced a usable completed step."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(cwd, env, "run", "crash()")
    assert proc.returncode == 1

    events = _parse_through_blizzard(proc.stdout)

    assert any(event["type"] == "error" for event in events)
    assert not any(event["type"] == "step_finish" for event in events)


@needs_blizzard
def test_mock_opencode_permission_denial_parses_through_the_real_run_jsonl_parser(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """``permission_denial()`` stages a ``permission`` event whose stdout still parses
    cleanly through the real parser, carrying the denied permission's name and patterns."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(
        cwd, env, "run", "permission_denial('bash', ['git push *']); verdict('deny', 'not allowed')"
    )
    assert proc.returncode == 0, proc.stderr

    events = _parse_through_blizzard(proc.stdout)

    permission_events = [event for event in events if event["type"] == "permission"]
    assert len(permission_events) == 1
    permission = permission_events[0]["permission"]
    assert permission is not None
    assert permission["id"]
    assert permission["permission"] == "bash"
    assert permission["patterns"] == ["git push *"]


@needs_blizzard
def test_mock_opencode_interrupted_tool_parses_through_the_real_run_jsonl_parser(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """``interrupt_tool()`` stages a ``tool_use`` event whose part's ``state.status`` is
    ``"error"`` — an interruption reads on OpenCode's wire exactly as a tool failure does,
    since there is no separate "interrupted" discriminator — and it still parses cleanly."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(
        cwd,
        env,
        "run",
        "interrupt_tool('bash', {'command': 'rm -rf /'}, error='interrupted by the user'); verdict('deny')",
    )
    assert proc.returncode == 0, proc.stderr

    events = _parse_through_blizzard(proc.stdout)

    tool_events = [event for event in events if event["type"] == "tool_use"]
    assert len(tool_events) == 1
    part = tool_events[0]["part"]
    assert part is not None
    assert part["tool"] == "bash"
    assert part["state"] is not None
    assert part["state"]["status"] == "error"
    assert part["state"]["error"] == "interrupted by the user"


@needs_blizzard
def test_mock_opencode_malformed_record_fails_the_real_run_jsonl_parser(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """``malformed_record()`` stages a line the real parser genuinely rejects — proving
    the production rejection path is exercised against this mock, not only against
    blizzard's own hand-built fixtures."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(cwd, env, "run", "malformed_record(); verdict('approve')")
    assert proc.returncode == 0, proc.stderr

    _assert_refused(_parse_through_blizzard(proc.stdout))


@needs_blizzard
def test_mock_opencode_usage_limit_error_parses_through_the_real_run_jsonl_parser(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """``usage_limit_error()`` stages the captured OpenCode limit shape —
    still parseable by the real parser, carrying the 429 status and usage-limit phrasing
    the real runner adapter's own ``classify_usage_limit`` reads (proven directly by that
    adapter's own unit tests in the sibling ``blizzard`` checkout)."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(cwd, env, "run", "usage_limit_error(); verdict('deny')")
    assert proc.returncode == 0, proc.stderr

    events = _parse_through_blizzard(proc.stdout)

    error_events = [event for event in events if event["type"] == "error"]
    assert len(error_events) == 1
    error = error_events[0]["error"]
    assert error is not None
    assert error["name"] == "AI_APICallError"
    assert error["status_code"] == 429
    assert "usage limit" in error["message"].lower()


@needs_blizzard
def test_mock_opencode_permission_denial_honors_an_explicit_permission_id(
    fenced_repo: tuple[Path, dict[str, str]],
) -> None:
    """``permission_id`` is a non-default kwarg no prior test exercised — the staged
    event must carry the caller's id rather than always minting a fresh one."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(
        cwd, env, "run", "permission_denial('bash', permission_id='perm_fixed_1'); verdict('deny')"
    )
    assert proc.returncode == 0, proc.stderr

    events = _parse_through_blizzard(proc.stdout)

    permission_events = [event for event in events if event["type"] == "permission"]
    assert len(permission_events) == 1
    permission = permission_events[0]["permission"]
    assert permission is not None
    assert permission["id"] == "perm_fixed_1"


@needs_blizzard
def test_mock_opencode_interrupted_tool_honors_an_explicit_call_id(fenced_repo: tuple[Path, dict[str, str]]) -> None:
    """``call_id`` is a non-default kwarg no prior test exercised — the staged tool
    part must carry the caller's call id rather than always minting a fresh one."""
    cwd, env = fenced_repo
    proc = _run_mock_opencode(cwd, env, "run", "interrupt_tool('bash', call_id='call_fixed_1'); verdict('deny')")
    assert proc.returncode == 0, proc.stderr

    events = _parse_through_blizzard(proc.stdout)

    tool_events = [event for event in events if event["type"] == "tool_use"]
    assert len(tool_events) == 1
    part = tool_events[0]["part"]
    assert part is not None
    assert part["call_id"] == "call_fixed_1"


@needs_blizzard
def test_mock_opencode_malformed_record_honors_an_explicit_line(fenced_repo: tuple[Path, dict[str, str]]) -> None:
    """An explicit ``line`` is a non-default kwarg no prior test exercised — a
    caller-chosen rejection shape (here, valid JSON missing a required field) must reach
    the wire verbatim, not just the default invalid-JSON line."""
    cwd, env = fenced_repo
    custom_line = '{"type": "tool_use", "sessionID": "s1"}'
    proc = _run_mock_opencode(cwd, env, "run", f"malformed_record(line={custom_line!r}); verdict('approve')")
    assert proc.returncode == 0, proc.stderr
    assert custom_line in proc.stdout

    _assert_refused(_parse_through_blizzard(proc.stdout))


def test_permission_denial_refuses_on_a_non_opencode_wire(fenced_repo: tuple[Path, dict[str, str]]) -> None:
    """The misbehaviour-injection plane (``permission_denial``, ``interrupt_tool``,
    ``malformed_record``, ``usage_limit_error``) is OpenCode-only — a facade whose wire
    has no JSONL stream to carry it fails the turn clearly, not silently no-op's."""
    cwd, env = fenced_repo
    proc = subprocess.run(
        [sys.executable, "-m", "blizzard_mock.harness.facades.claude_code", "-p", "permission_denial('bash')"],
        cwd=cwd,
        env=dict(env),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    assert "OpenCode-only" in proc.stdout


#: Mirror model -> the hub schema it mirrors, plus the real fields it deliberately omits.
#: A mirror model missing from this map fails, so a new one is mapped on purpose.
_MIRRORED: dict[str, tuple[str, frozenset[str]]] = {
    "AnalyticsCountView": ("AnalyticsCountView", frozenset()),
    "AnalyticsCountsResponse": ("AnalyticsCountsResponse", frozenset()),
    "AnalyticsSpendView": ("AnalyticsSpendView", frozenset({"estimated_cost_usd"})),
    "AnalyticsSpendResponse": ("AnalyticsSpendResponse", frozenset()),
    "ApplyResponse": ("ApplyResponse", frozenset()),
    "ArtifactView": ("ArtifactView", frozenset()),
    "EnvelopeArtifact": ("EnvelopeArtifact", frozenset()),
    # The mock models one prerequisite at a time; the real default preserves that
    # compatible single-prerequisite view.
    "BlockedView": ("BlockedView", frozenset({"unmet_count"})),
    "ChunkDetail": (
        "ChunkDetail",
        # The runner reads identity, fence, route, escalation, and questions, and the
        # operator-verb affordances derive from status and node alone; the rest of the
        # operator aggregate is optional on the real schema and never mirrored.
        frozenset(
            {
                "awaiting_external_merge",
                "blocked",
                "bounces",
                "cost",
                "closed_prs",
                "current_node_name",
                "decision",
                "flow_places",
                "flow_record",
                "graph_created_at",
                "graph_name",
                "intended_migration",
                "landed",
                "landed_repos",
                "migrations",
                "neighborhood",
                "open_prs",
                "pause",
                "pending",
                "repository_targets",
                # Fence-relevant on the real side — `Fenced.out` reads it — but the mock
                # models the fence through `latest_epoch`, with no restart concept to fill it.
                "requeues",
                "resolutions",
                "restarts",
                "usage",
            }
        ),
    ),
    "EnvelopeChoice": ("EnvelopeChoice", frozenset()),
    "ChunkEscalationView": ("ChunkEscalationView", frozenset()),
    "ChunkStatusView": ("ChunkStatusView", frozenset({"pause", "restart_epochs", "decision"})),
    "ChunkUsageTotalView": ("ChunkUsageTotalView", frozenset()),
    "ExternalSubscriptionUsageWindowView": ("ExternalSubscriptionUsageWindowView", frozenset()),
    "FindingView": ("FindingView", frozenset()),
    "GardenProposalClosureView": ("GardenProposalClosureView", frozenset()),
    "GardenProposalView": ("GardenProposalView", frozenset()),
    "GardenProposalsPageView": ("GardenProposalsPageView", frozenset()),
    "GraphArtifact": ("GraphArtifact", frozenset()),
    "HostAddResponse": ("HostAddResponse", frozenset()),
    "HostFactAck": ("HostFactAck", frozenset()),
    "HostRecordResponse": ("HostRecordResponse", frozenset()),
    "HostRunnerView": ("HostRunnerView", frozenset()),
    "HubAdvanceResponse": ("HubAdvanceResponse", frozenset()),
    "LeaseTranscriptView": ("LeaseTranscriptView", frozenset()),
    "MeTenantView": ("MeTenant", frozenset()),
    "MeView": ("MeResponse", frozenset()),
    "NodeConfig": ("NodeConfig", frozenset()),
    "Candidate": ("Candidate", frozenset()),
    "Plan": ("Plan", frozenset()),
    "ProducesEntry": ("ProducesEntry", frozenset()),
    "NodeEnvelope": ("NodeEnvelope", frozenset()),
    "QuestionView": ("QuestionView", frozenset()),
    "QueuePeekEntry": ("QueuePeekEntry", frozenset()),
    "QueuePeekResponse": ("QueuePeekResponse", frozenset()),
    "RepositoryTarget": ("RepositoryTarget", frozenset()),
    "RotatePolicyView": ("RotatePolicyView", frozenset()),
    "RouteClaimResponse": ("RouteClaimResponse", frozenset()),
    "RouteTokenRekeyResponse": ("RouteTokenRekeyResponse", frozenset()),
    "ReleaseResponse": ("ReleaseResponse", frozenset()),
    "RouteView": ("RouteView", frozenset()),
    "RunnerAddResponse": ("RunnerAddResponse", frozenset()),
    "RunnerCapabilityView": ("RunnerCapability", frozenset()),
    "RunnerDecliningView": ("RunnerDecliningView", frozenset()),
    "RunnerEnrollmentResponse": ("RunnerEnrollmentResponse", frozenset()),
    "RunnerFactAck": ("RunnerFactAck", frozenset()),
    "RunnerIdentityRefusal": ("RunnerIdentityProblem", frozenset({"type", "title", "detail", "instance", "status"})),
    "RunnerIdentityProblem": ("RunnerIdentityProblem", frozenset()),
    "RunnerIdentityView": ("RunnerIdentityView", frozenset()),
    # The mock models no graph set, so it flags no gate as unenforceable; the real field is optional.
    "RunnerRegistrationResponse": ("RunnerRegistrationResponse", frozenset({"unenforceable_gates"})),
    "RunnerVersionRefusal": ("RunnerVersionProblem", frozenset({"type", "title", "instance", "status"})),
    "RunnerVersionProblem": ("RunnerVersionProblem", frozenset()),
    "RunnerBindingView": ("RunnerBindingView", frozenset()),
    "RunnerView": ("RunnerView", frozenset()),
    # Scopes are the deployment's global vocabulary in the mock, held in no project.
    "ScopeView": ("ScopeView", frozenset({"project_id", "project_slug", "project_name"})),
    "ServedProjectView": ("ServedProjectView", frozenset()),
    "SubscriptionUsageView": ("SubscriptionUsageView", frozenset()),
    "SystemArtifactView": ("SystemArtifactView", frozenset()),
    "TranscriptSegmentAck": ("TranscriptSegmentAck", frozenset()),
    "UrgencyRef": ("UrgencyRef", frozenset()),
    "VersionWindowView": ("VersionWindowView", frozenset()),
    "WorkItemAuthorView": ("WorkItemAuthorView", frozenset()),
    "WorkItemEntry": ("WorkItemEntry", frozenset()),
    "WorkItemsView": ("WorkItemsView", frozenset()),
    "ArtifactCheckRequest": ("ArtifactCheckRequest", frozenset()),
    "ArtifactCheckResponse": ("ArtifactCheckResponse", frozenset()),
}

#: Mirrors with no schema to compare against, and why. ``RouteClaimConflict`` is the real
#: claim route's 409 body, which the real hub declares no response model for — so it is
#: absent from the spec entirely and this guard cannot reach it.
_UNSCHEMAED = {"RouteClaimConflict"}

#: Request-body mirrors, invisible to ``_mirror_models`` since they live in ``mock_hub.api.deps``.
_MIRRORED_BODIES: dict[str, tuple[str, frozenset[str]]] = {
    "ActiveDormantReleaseBody": ("ActiveDormantReleaseRequest", frozenset()),
    "ArtifactCheckBody": ("ArtifactCheckRequest", frozenset()),
    "ClaimedRepositoryTargetBody": ("ClaimedRepositoryTarget", frozenset()),
    "CompletionBody": ("CompletionSubmission", frozenset()),
    "PlanRequest": ("PlanRequest", frozenset()),
    "RouteClaimBody": ("RouteClaim", frozenset()),
    "HostAddBody": ("HostAddRequest", frozenset()),
    "HostFactBatchBody": ("HostFactBatch", frozenset()),
    "HostFactBody": ("RunnerFact", frozenset()),
    "HostReportBody": ("HostReportRequest", frozenset()),
    "HostRunnerAddBody": ("HostRunnerAddRequest", frozenset()),
    "HostWorkspaceBody": ("HostWorkspace", frozenset()),
    "IncompleteBindingReleaseBody": ("IncompleteBindingReleaseRequest", frozenset()),
    "QueuePeekBody": ("QueuePeekRequest", frozenset()),
    "RunnerAddBody": ("RunnerAddRequest", frozenset()),
    "RunnerBindingBody": ("RunnerBinding", frozenset()),
    "RunnerCapabilityBody": ("RunnerCapability", frozenset()),
    "RunnerDecliningBody": ("RunnerDeclining", frozenset()),
    "RunnerRegistrationBody": ("RunnerRegistrationRequest", frozenset()),
    "RunnerRetireBody": ("RunnerRetireRequest", frozenset()),
    "RunnerSubscriptionDeclarationBody": ("RunnerSubscriptionDeclaration", frozenset()),
    "SidechainSegmentBody": ("SidechainSegmentView-Input", frozenset()),
    "ToolCallSegmentBody": ("ToolCallSegmentView", frozenset()),
    "ThrottleReleaseBody": ("ThrottleReleaseRequest", frozenset()),
    "TranscriptSegmentBatchBody": ("TranscriptSegmentBatch", frozenset()),
    "TranscriptSegmentRecordBody": ("TranscriptSegmentRecord", frozenset()),
    "TurnSegmentBody": ("TurnSegmentView-Input", frozenset()),
}


def _mirror_models() -> dict[str, type[BaseModel]]:
    return {
        name: obj
        for name, obj in vars(mirror).items()
        if inspect.isclass(obj) and issubclass(obj, BaseModel) and obj.__module__ == mirror.__name__
    }


def _deps_mirror_bodies() -> dict[str, type[BaseModel]]:
    """Every ``deps`` request body marked ``MirroredWireBody`` — the request-body
    counterpart to ``_mirror_models``'s module-membership scan, since ``deps`` also holds
    bodies that are deliberately NOT field-for-field mirrors."""
    return {
        name: obj
        for name, obj in vars(deps).items()
        if inspect.isclass(obj) and issubclass(obj, deps.MirroredWireBody) and obj is not deps.MirroredWireBody
    }


def _hub_schemas() -> dict[str, Any]:
    return json.loads(_sibling(_HUB_SPEC))["components"]["schemas"]


@pytest.mark.needs_blizzard
@pytest.mark.parametrize(
    ("kind", "schema", "status"),
    [
        ("claim-terminal", "RouteClaimTerminalProblem", 409),
        ("claim-not-ready", "RouteClaimNotReadyProblem", 409),
        ("claim-dependency", "RouteClaimDependencyProblem", 409),
        ("claim-incompatible", "RouteClaimIncompatibleProblem", 409),
        ("claim-conflict", "RouteClaimConflictProblem", 409),
        ("claim-paused", "RouteClaimPausedProblem", 403),
        ("claim-runner-retired", "ClaimRunnerRetiredProblem", 403),
        ("claim-runner-unregistered", "ClaimRunnerUnregisteredProblem", 403),
        ("claim-runner-version-refused", "ClaimRunnerVersionRefusedProblem", 403),
    ],
)
def test_claim_problem_fields_match_hub_schema(kind: str, schema: str, status: int) -> None:
    from blizzard_mock.mock_hub.api.routes import _claim_refusal  # pyright: ignore[reportPrivateUsage]  # parity seam
    from blizzard_mock.mock_hub.app import create_app

    response = _claim_refusal(
        create_app().state.service,
        "chunk",
        status,
        kind,
        "Denied",
        {"detail": "denied", "status": "done", "reason": "capability", "chunk_id": "chunk"},
    )
    body = json.loads(bytes(response.body))
    assert set(body) == set(_hub_schemas()[schema]["properties"])
    assert body["status"] == status


@needs_blizzard
def test_release_problem_fields_match_hub_schema() -> None:
    from starlette.requests import Request

    from blizzard_mock.mock_hub.api.routes import (
        _resource_refusal,  # pyright: ignore[reportPrivateUsage]  # parity seam
    )
    from blizzard_mock.mock_hub.app import create_app

    request = Request({"type": "http", "method": "POST", "path": "/release", "headers": [], "query_string": b""})
    response = _resource_refusal(
        create_app().state.service,
        request,
        "chunk",
        409,
        "release-refusal",
        "Release refused",
        {"chunk_id": "chunk", "detail": "denied", "reason": "stale"},
    )
    assert set(json.loads(bytes(response.body))) == set(_hub_schemas()["ReleaseProblem"]["properties"])


@needs_blizzard
def test_environment_demand_bounds_match_hub_patch_schema() -> None:
    real = _hub_schemas()["ChunkPatchRequest"]["properties"]["environments_wanted"]
    for model in (ChunkSpec, ChunkState):
        mock = model.model_json_schema()["properties"]["environments_wanted"]
        assert (mock["minimum"], mock["maximum"], mock["default"]) == (
            real["minimum"],
            real["maximum"],
            real["default"],
        )


def _wire_field_names(model: type[BaseModel]) -> set[str]:
    """A model's own field set, on the wire — a field's alias when it carries one (a
    Python keyword like `class` mirrored as `class_`), its Python name otherwise. The
    real schema's `properties` are alias-shaped throughout, so comparing against raw
    `model_fields` keys would flag every aliased field as both missing and extra."""
    return {f.alias or name for name, f in model.model_fields.items()}


@needs_blizzard
def test_every_mirror_model_is_mapped_to_a_real_schema() -> None:
    assert set(_mirror_models()) == set(_MIRRORED) | _UNSCHEMAED


@needs_blizzard
def test_every_mirrored_wire_body_is_mapped_to_a_real_schema() -> None:
    """``_MIRRORED_BODIES`` used to be checked only from below —
    every KEY in it was field-diffed, but nothing asserted the map was complete, so a new
    ``MirroredWireBody`` added to ``deps`` without a matching entry shipped silently
    unchecked. Mirrors ``test_every_mirror_model_is_mapped_to_a_real_schema`` above."""
    assert set(_deps_mirror_bodies()) == set(_MIRRORED_BODIES)


@needs_blizzard
@pytest.mark.parametrize("name", sorted(_MIRRORED_BODIES))
def test_transcript_body_field_set_agrees_with_the_real_schema(name: str) -> None:
    """The same field-set diff for the transcript lane's request bodies, which
    ``_mirror_models`` cannot see (`bzh:wire-change-extends-mock`)."""
    schema_name, omitted = _MIRRORED_BODIES[name]
    schemas = _hub_schemas()
    assert schema_name in schemas, f"{schema_name} is gone from the hub spec — the mirror names a schema that left"
    real = set(schemas[schema_name].get("properties", {}))
    mirrored = _wire_field_names(getattr(deps, name))
    assert mirrored - real == set(), f"{name} carries fields the real schema has not: {sorted(mirrored - real)}"
    assert real - mirrored == omitted, f"{name} omits {sorted(real - mirrored)}, declared {sorted(omitted)}"


@needs_blizzard
@pytest.mark.parametrize("name", sorted(_MIRRORED))
def test_mirror_field_set_agrees_with_the_real_schema(name: str) -> None:
    schema_name, omitted = _MIRRORED[name]
    schemas = _hub_schemas()
    assert schema_name in schemas, f"{schema_name} is gone from the hub spec — the mirror names a schema that left"
    real = set(schemas[schema_name].get("properties", {}))
    mirrored = _wire_field_names(_mirror_models()[name])
    assert mirrored - real == set(), f"{name} carries fields the real schema has not: {sorted(mirrored - real)}"
    assert real - mirrored == omitted, f"{name} omits {sorted(real - mirrored)}, declared {sorted(omitted)}"


@needs_blizzard
def test_accepted_fact_kinds_match_the_real_vocabulary() -> None:
    """The batched ``/events`` dispatch and the real ``foundation/fact_kinds`` constants name the same
    kinds — a real-side kind the mock never learned would be rejected, silently."""
    real = set(re.findall(r'^[A-Z_]+ = "([a-z_]+\.[a-z_]+)"$', _sibling(_FACT_KINDS_SOURCE), re.MULTILINE))
    mirrored = {
        value for name, value in vars(hub_service).items() if name.isupper() and isinstance(value, str) and "." in value
    }
    assert mirrored == real


def _enum_values(source: str, name: str) -> dict[str, str]:
    classes = [node for node in ast.parse(source).body if isinstance(node, ast.ClassDef) and node.name == name]
    assert len(classes) == 1, f"expected one {name} declaration"
    values: dict[str, str] = {}
    for node in classes[0].body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        assert isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name), (
            f"unsupported {name} member declaration"
        )
        assert isinstance(node.value, ast.Constant) and isinstance(node.value.value, str), (
            f"unsupported {name} member value"
        )
        values[node.targets[0].id] = node.value.value
    return values


def _literal_values(source: str, name: str) -> set[str]:
    declarations = [
        node
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    ]
    assert len(declarations) == 1, f"expected one {name} declaration"
    value = declarations[0].value
    assert isinstance(value, ast.Subscript) and isinstance(value.value, ast.Name) and value.value.id == "Literal", (
        f"unsupported {name} declaration"
    )
    elements = value.slice.elts if isinstance(value.slice, ast.Tuple) else [value.slice]
    assert all(isinstance(element, ast.Constant) and isinstance(element.value, str) for element in elements), (
        f"unsupported {name} literal"
    )
    return {
        element.value for element in elements if isinstance(element, ast.Constant) and isinstance(element.value, str)
    }


@needs_blizzard
def test_claim_denial_reasons_match_the_real_vocabulary() -> None:
    """The incompatible claim ``409`` body appears in no OpenAPI schema, so the mock's ``reason``
    values are pinned to the real ``ClaimDenialReason`` here: a runner reads the value to tell a
    project denial from a capability one."""
    real = _enum_values(_sibling(_CLAIM_DENIALS_SOURCE), "ClaimDenialReason")
    # The mock never denies a claim on binding.
    omitted = {"binding"}
    mirrored = {
        hub_service.CLAIM_DENIED_CAPABILITY,
        hub_service.CLAIM_DENIED_PROJECT,
        hub_service.CLAIM_DENIED_TARGETS,
        hub_service.CLAIM_DENIED_ENVIRONMENT,
    }
    assert mirrored | omitted == set(real.values()), "claim denial vocabulary differs"
    assert real["CAPABILITY"] == hub_service.CLAIM_DENIED_CAPABILITY
    assert real["PROJECT"] == hub_service.CLAIM_DENIED_PROJECT
    assert real["TARGETS"] == hub_service.CLAIM_DENIED_TARGETS
    assert real["ENVIRONMENT"] == hub_service.CLAIM_DENIED_ENVIRONMENT


@needs_blizzard
def test_hub_event_kinds_match_the_real_vocabulary() -> None:
    """``create event`` routes the hub's own kinds to ``hub_event_log`` by the real
    ``HubEventKind``, and lets a runner report only the kinds both logs carry — a hub kind
    the mock never learned would land in a tenant's log."""
    event_kinds = _literal_values(_sibling(_EVENT_LOG_SOURCE), "EventLogKind")
    hub_kinds = _literal_values(_sibling(_HUB_EVENTS_SOURCE), "HubEventKind")
    assert set(HUB_EVENT_KINDS) == hub_kinds
    assert set(EXPORT_EVENT_KINDS) == hub_kinds & event_kinds, "shared event vocabulary differs"


def _named_set(source: str, name: str) -> set[str]:
    """A module-level ``name = frozenset({...})`` of string constants, each written out or named by one."""
    assigned = {
        target.id: node.value
        for node in ast.parse(source).body
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    }
    value = assigned.get(name)
    assert isinstance(value, ast.Call) and len(value.args) == 1 and isinstance(value.args[0], ast.Set), (
        f"unsupported {name} declaration"
    )
    return {
        str(ast.literal_eval(assigned[item.id] if isinstance(item, ast.Name) else item)) for item in value.args[0].elts
    }


@needs_blizzard
def test_projected_event_kinds_match_the_real_set() -> None:
    """The event filler draws no projected kind, so one the mock never learned would be written as a row the hub
    never records."""
    assert set(PROJECTED_EVENT_KINDS) == _named_set(_sibling(_CHUNK_MODEL_SOURCE), "PROJECTED_EVENT_KINDS")


@needs_blizzard
def test_claim_denial_guard_rejects_a_new_single_quoted_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    sibling = _sibling
    source = sibling(_CLAIM_DENIALS_SOURCE).replace(
        '    BINDING = "binding"', "    BINDING = 'binding'\n    FUTURE = 'future'"
    )
    assert "FUTURE" in source

    def mutated_sibling(path: Path) -> str:
        return source if path == _CLAIM_DENIALS_SOURCE else sibling(path)

    monkeypatch.setitem(test_claim_denial_reasons_match_the_real_vocabulary.__globals__, "_sibling", mutated_sibling)
    with pytest.raises(AssertionError, match="claim denial vocabulary differs"):
        test_claim_denial_reasons_match_the_real_vocabulary()


@needs_blizzard
def test_event_guard_rejects_a_new_single_quoted_shared_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    sibling = _sibling
    source = sibling(_EVENT_LOG_SOURCE).replace(
        "EventLogKind = Literal[", "EventLogKind = Literal[\n    'hub-started',"
    )
    assert "'hub-started'" in source

    def mutated_sibling(path: Path) -> str:
        return source if path == _EVENT_LOG_SOURCE else sibling(path)

    monkeypatch.setitem(test_hub_event_kinds_match_the_real_vocabulary.__globals__, "_sibling", mutated_sibling)
    with pytest.raises(AssertionError, match="shared event vocabulary differs"):
        test_hub_event_kinds_match_the_real_vocabulary()


@needs_blizzard
def test_hub_global_tables_match_the_real_schema() -> None:
    """``reset --store hub`` keeps the hub's global tables by this hand-kept list when
    ``blizzard`` is not importable — a global table it missed would be emptied."""
    block = re.search(
        r"^GLOBAL_TABLES: frozenset\[str\] = frozenset\(\n(.*?)^\)$", _sibling(_HUB_SCHEMA_SOURCE), re.M | re.S
    )
    assert block is not None, f"no GLOBAL_TABLES declaration in {_HUB_SCHEMA_SOURCE}"
    real = set(re.findall(r'^\s*"([a-z_]+)",', block.group(1), re.MULTILINE))
    assert real == HUB_GLOBAL_TABLES


def _transposable(entry_point: Callable[..., Any]) -> list[str]:
    """Positional parameter names whose annotation is shared with another positional one."""
    try:
        parameters = inspect.signature(entry_point).parameters.values()
    except (TypeError, ValueError):
        return []
    positional = [p for p in parameters if p.name != "self" and p.kind in (p.POSITIONAL_OR_KEYWORD, p.POSITIONAL_ONLY)]
    annotations = [str(p.annotation) for p in positional]
    return [p.name for p in positional if annotations.count(str(p.annotation)) > 1]


@pytest.mark.parametrize(
    "module", [hub_service, hub_state, runner_service, runner_gateway], ids=lambda m: m.__name__.split(".")[-2]
)
def test_no_mirror_entry_point_takes_transposable_positional_arguments(module: ModuleType) -> None:
    """Two adjacent same-typed positional parameters swap silently at a call site and the
    mock answers a plausible wrong thing, so every such parameter is keyword-only."""
    offenders = [
        f"{cls.__name__}.{fname}({', '.join(shared)})"
        for cls in vars(module).values()
        if inspect.isclass(cls) and cls.__module__ == module.__name__
        for fname, fun in vars(cls).items()
        if callable(fun) and (not fname.startswith("_") or fname == "__init__")
        for shared in [_transposable(fun)]
        if shared
    ]
    assert not offenders, f"transposable positional parameters: {offenders}"
