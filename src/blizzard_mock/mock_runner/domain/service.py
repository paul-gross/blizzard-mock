"""``MockRunnerService`` — the mock runner's driving rules over a hub gateway and levers.

The domain layer (``bzh:domain-core``): performs the runner's outbound
protocol against a hub, exactly as the real runner does, but under lever
control — each distorts one outbound call.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

from blizzard_mock.clock import Clock
from blizzard_mock.harness_identity import CLAUDE_CODE_HARNESS_ID
from blizzard_mock.levers import ILeverStore
from blizzard_mock.mock_runner.domain.gateway import IHubGateway
from blizzard_mock.mock_runner.domain.levers import RunnerLever
from blizzard_mock.mock_runner.domain.models import Held

#: What a driver that supplies no snapshot reports — one default binding, since an empty snapshot works nothing.
DEFAULT_CAPABILITIES: list[dict[str, Any]] = [{"harness_id": "claude_code", "default": True}]
#: The runner-fact kind that advances the hub's fence (``blizzard.foundation.fact_kinds.LEASE_MINTED``).
LEASE_MINTED = "lease.minted"
#: The runner-fact kind that records retries-exhausted (``blizzard.foundation.fact_kinds.ESCALATION_RECORDED``).
ESCALATION_RECORDED = "escalation.recorded"
#: The remaining fact kinds this driver can push over ``/events`` — not
#: fence-advancing.
QUESTION_ASKED = "question.asked"
RUNNER_LOCALLY_PAUSED = "runner.locally_paused"
RUNNER_LOCALLY_RESUMED = "runner.locally_resumed"
EVENT_RECORDED = "event.recorded"
EXTERNAL_SUBSCRIPTION_USAGE_SAMPLED = "external_subscription_usage.sampled"
EXTERNAL_SUBSCRIPTION_USAGE_MISSED = "external_subscription_usage.missed"


def _placeholder_turn(timestamp: str) -> dict[str, Any]:
    """A minimal, validation-passing turn — the mock hub never interprets content."""
    return {
        "index": 0,
        "kind": "asst",
        "timestamp": timestamp,
        "text": "mock turn",
        "tool": None,
        "thinking_redacted": False,
        "sidechain": None,
        "truncated": False,
    }


class MockRunnerService:
    """The composition-root-wired driver every mock-runner control route delegates to."""

    def __init__(
        self, gateway: IHubGateway, levers: ILeverStore, clock: Clock, *, name: str, workspace_id: str
    ) -> None:
        self._gw = gateway
        self._levers = levers
        self._clock = clock
        self._name = name
        #: The hub-minted id the latest successful registration answered — ``None`` until one
        #: has, as the real runner's identity row is. Nothing sends it: the token is the identity.
        self._runner_id: str | None = None
        self._workspace_id = workspace_id
        self._held: dict[str, Held] = {}
        #: The repository targets each matched-peeked chunk named, echoed on its claim as the ones prepared.
        self._peeked_targets: dict[str, list[dict[str, Any]]] = {}
        #: The fact lane's one monotonic sequence, shared by every kind this driver pushes: the hub keeps
        #: one high-water mark per runner, so a second counter would replay as ``already_applied``.
        self._runner_seq = 0
        #: The transcript lane's own sequence — independent of ``_runner_seq``'s.
        self._transcript_seq = 0
        #: The mock's own local git-commit declaration store —
        #: ``lease_id -> repo -> {forge, repo, branch, commit}``, latest-wins.
        self._git_commit_declarations: dict[str, dict[str, dict[str, str]]] = {}

    @property
    def levers(self) -> ILeverStore:
        return self._levers

    @property
    def runner_id(self) -> str | None:
        return self._runner_id

    def reset(self) -> None:
        self._held.clear()
        self._runner_seq = 0
        self._transcript_seq = 0
        self._git_commit_declarations.clear()
        self._levers.clear_all()

    # -- drive verbs -------------------------------------------------------

    def _observed(self, status: int, body: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {"status": status, "response": body, "headers": self._gw.last_response_headers()}
        if status >= 400:
            result["refusal"] = self._gw.last_nonclaim_refusal()
        return result

    def register(
        self,
        *,
        capabilities: list[dict[str, Any]] | None = None,
        subscriptions: list[dict[str, Any]] | None = None,
        declining: list[dict[str, Any]] | None = None,
        shell_checks: bool | None = None,
    ) -> dict[str, Any]:
        """Register with the hub. ``capabilities`` is the raw
        ``{harness_id, version?, tiers?, supported_models?, default?}`` snapshot a test wants the hub to see —
        settable directly, with no real harness adapter behind it. ``subscriptions``
        is forwarded only when supplied, driving the hub's rosterless fallback when it
        is left out; ``declining`` likewise, the throttle reasons a runner reports saying no."""
        self._apply_delay(None)
        status, body = self._gw.register(
            name=self._name,
            workspace_id=self._workspace_id,
            capabilities=DEFAULT_CAPABILITIES if capabilities is None else capabilities,
            subscriptions=subscriptions,
            declining=declining,
            shell_checks=shell_checks,
        )
        registered_id = body.get("runner_id")
        if status in (200, 201) and isinstance(registered_id, str):
            self._runner_id = registered_id
        return self._observed(status, body)

    def peek(self) -> dict[str, Any]:
        self._apply_delay(None)
        status, body = self._gw.peek()
        return self._observed(status, body)

    def peek_matched(
        self,
        *,
        capabilities: list[dict[str, Any]] | None = None,
        policy: str = "pass-over",
        enrolled: bool = True,
        shell_checks: bool | None = None,
        shell_only: bool | None = None,
    ) -> dict[str, Any]:
        """The matched fleet peek — ``POST /queue/peek`` under this driver's bearer token.
        ``enrolled=False`` drives the tokenless case, which the hub refuses ``401``."""
        self._apply_delay(None)
        status, body = self._gw.peek_matched(
            enrolled=enrolled,
            capabilities=capabilities or [],
            policy=policy,
            shell_checks=shell_checks,
            shell_only=shell_only,
        )
        if status == 200:
            for entry in body.get("entries", []):
                if entry.get("repository_targets") is not None:
                    self._peeked_targets[entry["chunk_id"]] = entry["repository_targets"]
        return self._observed(status, body)

    def claim(self, chunk_id: str, environment_ids: list[str], *, shell_checks: bool | None = None) -> dict[str, Any]:
        """Claim a chunk and record the held lease; report ``lease.minted`` (D-044)."""
        self._apply_delay(chunk_id)
        claim_body: dict[str, Any] = {
            "chunk_id": chunk_id,
            "workspace_id": self._workspace_id,
            "environment_ids": environment_ids,
        }
        if shell_checks is not None:
            claim_body["shell_checks"] = shell_checks
        targets = self._peeked_targets.get(chunk_id)
        if targets is not None:
            claim_body["repository_targets"] = [
                {
                    "repository_id": t["repository_id"],
                    "base_branch": t["base_branch"],
                    "history": t.get("history", "any"),
                }
                for t in targets
            ]
        status, body = self._gw.claim(claim_body)
        if status != 201:
            return {
                "claimed": False,
                "status": status,
                "response": body,
                "headers": self._gw.last_response_headers(),
                "refusal": self._gw.last_claim_refusal(),
            }
        envelope = body.get("envelope", {})
        node_id = envelope.get("node", {}).get("node_id", "")
        held_epoch = int(envelope.get("epoch", 0)) + 1  # the real runner mints latest+1
        route_token = body.get("route_token")
        held = Held(chunk_id=chunk_id, epoch=held_epoch, from_node_id=node_id, route_token=route_token)
        self._held[chunk_id] = held
        self._report_lease(held, shell=envelope.get("node", {}).get("mode") == "shell")
        result = {"claimed": True, "status": status, "from_node_id": node_id, "epoch": held_epoch, "response": body}
        if held.lease_id:
            result["lease_id"] = held.lease_id
        return result

    def check_plan(self, chunk_id: str, overrides: dict[str, Any]) -> dict[str, Any]:
        held = self._held.get(chunk_id)
        request: dict[str, Any] = {}
        if held is not None:
            request.update(
                route_token=held.route_token, lease_id=held.lease_id, epoch=held.epoch, from_node_id=held.from_node_id
            )
        status, response = self._gw.check_plan(chunk_id, {**request, **overrides})
        return self._observed(status, response)

    def claim_next(self, environment_ids: list[str], *, strict: bool = False) -> dict[str, Any]:
        """Peek, select, and claim in one call — the mock's structural
        sibling of the real runner's ``ReadyQueue`` peek seam. Reach-ahead by default:
        the first unmarked entry at any depth in the peeked list; ``strict`` holds at a
        marked head and claims nothing instead."""
        status, body = self._gw.peek()
        if status != 200:
            return {"claimed": False, **self._observed(status, body)}
        entry = self._select_next(body.get("entries", []), strict=strict, capacity=len(environment_ids))
        if entry is None:
            return {"claimed": False, "reason": "no unmarked entry in the peeked queue"}
        return self.claim(entry["chunk_id"], environment_ids[: entry.get("environments_wanted", 1)])

    def release_incomplete_binding(self, chunk_id: str, body: dict[str, Any]) -> dict[str, Any]:
        status, response = self._gw.release_incomplete_binding(chunk_id, body)
        if status == 200:
            self._held.pop(chunk_id, None)
        return self._observed(status, response)

    def rekey_for_recovery(self, *, chunk_id: str, route_id: str) -> dict[str, Any]:
        status, response = self._gw.rekey_for_recovery(chunk_id=chunk_id, route_id=route_id)
        return self._observed(status, response)

    def release_throttled(self, chunk_id: str, body: dict[str, Any]) -> dict[str, Any]:
        status, response = self._gw.release_throttled(chunk_id, body)
        if status == 200:
            self._held.pop(chunk_id, None)
        return self._observed(status, response)

    @staticmethod
    def _select_next(entries: list[dict[str, Any]], *, strict: bool, capacity: int = 1) -> dict[str, Any] | None:
        entries = [entry for entry in entries if entry.get("environments_wanted", 1) <= capacity]
        if not entries:
            return None
        if strict:
            head = entries[0]
            return None if head.get("blocked") is not None else head
        for entry in entries:
            if entry.get("blocked") is None:
                return entry
        return None

    def complete(
        self,
        chunk_id: str,
        *,
        choice: str,
        reason: str | None = None,
        reason_truncated: bool = False,
        artifacts: list[dict[str, Any]] | None = None,
        check_results: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Submit the held node-step's completion, distorted by any armed lever.

        ``artifacts``/``check_results`` default empty, set by a
        produces/checks-aware test to drive the hub's backstops.
        """
        self._apply_delay(chunk_id)
        held = self._held.get(chunk_id)
        if held is None:
            return {"drove": False, "reason": f"chunk {chunk_id} not claimed by this driver"}

        if self._pull(RunnerLever.UNREACHABLE, chunk_id):
            # Vanish mid-lease: never call the hub, leaving a claimed-but-unfinished chunk.
            return {"drove": False, "reason": "runner unreachable mid-lease"}

        epoch = held.epoch
        if self._pull(RunnerLever.STALE_EPOCH, chunk_id):
            epoch = max(held.epoch - 1, 0)  # a zombie fence the hub rejects (D-007)
        from_node = held.from_node_id
        if self._pull(RunnerLever.CONFLICTING_FACT, chunk_id):
            from_node = "conflicting-node"  # a fact that does not match the hub's current node

        # Route capability token: stamp the held claim's own
        # plaintext by default, unless a lever overrides it for this call.
        route_token = held.route_token
        if self._pull(RunnerLever.OMIT_ROUTE_TOKEN, chunk_id):
            route_token = None
        if self._pull(RunnerLever.STALE_ROUTE_TOKEN, chunk_id):
            route_token = "mock-stale-route-token-does-not-match-any-live-route"

        submission: dict[str, Any] = {
            "choice": choice,
            "epoch": epoch,
            "from_node_id": from_node,
            "reason": reason,
            "reason_truncated": reason_truncated,
            "check_results": check_results or [],
            "artifacts": artifacts or [],
        }
        if route_token is not None:
            submission["route_token"] = route_token
        if held.lease_id is not None:
            submission["lease_id"] = held.lease_id
        held.last_submission = submission
        status, body = self._gw.submit_completion(chunk_id, submission)
        headers = self._gw.last_response_headers()

        replayed: dict[str, Any] | None = None
        if self._pull(RunnerLever.REPLAY, chunk_id):
            rstatus, rbody = self._gw.submit_completion(chunk_id, submission)  # duplicate delivery
            replayed = {"status": rstatus, "response": rbody, "headers": self._gw.last_response_headers()}

        if self._pull(RunnerLever.DROP_ACK, chunk_id):
            # Lose the ack: report over the wire but do not advance the held lease.
            return {
                "drove": True,
                "dropped_ack": True,
                "status": status,
                "response": body,
                "replayed": replayed,
                "headers": headers,
            }

        if status == 200:
            self._advance(chunk_id, body)
        return {"drove": True, "status": status, "response": body, "replayed": replayed, "headers": headers}

    def get_chunk(self, chunk_id: str) -> dict[str, Any]:
        self._apply_delay(chunk_id)
        status, body = self._gw.get_chunk(chunk_id)
        return self._observed(status, body)

    def chunk_statuses(self, chunk_ids: list[str]) -> dict[str, Any]:
        """The runner tick's slim batch status read — not scoped to one chunk, so the
        delay lever (unlike :meth:`get_chunk`'s) is looked up fleet-wide, mirroring
        ``peek``'s own ``None``-keyed delay."""
        self._apply_delay(None)
        status, body = self._gw.chunk_statuses(chunk_ids)
        return self._observed(status, body)

    def held(self, chunk_id: str) -> Held | None:
        return self._held.get(chunk_id)

    def declare_git_commit(self, lease_id: str, *, forge: str, repo: str, branch: str, commit: str) -> dict[str, Any]:
        """Record a worker's explicit git-commit declaration for ``repo`` against
        ``lease_id`` — the mock's own structural sibling of the real
        runner's ``GitCommitDeclarationService.declare``. Append-and-read-newest per
        ``(lease_id, repo)``, no hub call: the served route and the ``/_drive/*`` lever
        both land here."""
        self._git_commit_declarations.setdefault(lease_id, {})[repo] = {
            "forge": forge,
            "repo": repo,
            "branch": branch,
            "commit": commit,
        }
        return {"recorded": True, "lease_id": lease_id, "repo": repo}

    def git_commits_for_lease(self, lease_id: str) -> dict[str, dict[str, str]]:
        """The lease's declared git commits, newest per repo — the read-back a service
        test drives via ``/_drive/get-git-commits``."""
        return dict(self._git_commit_declarations.get(lease_id, {}))

    def escalate(
        self,
        chunk_id: str,
        *,
        takeover_command: str = "",
        wrapped_takeover_command: str = "",
        cause: str | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        """Push an ``escalation.recorded`` fact via ``/events``, fenced by the held epoch."""
        self._apply_delay(chunk_id)
        held = self._held.get(chunk_id)
        if held is None:
            return {"drove": False, "reason": f"chunk {chunk_id} not claimed by this driver"}
        payload = {
            "chunk_id": chunk_id,
            "epoch": held.epoch,
            "takeover_command": takeover_command,
            "wrapped_takeover_command": wrapped_takeover_command,
            "cause": cause,
            "detail": detail,
        }
        status, response = self._push_fact(ESCALATION_RECORDED, self._stamped(held, payload))
        return {
            "drove": True,
            "status": status,
            "response": response,
            "headers": self._gw.last_response_headers(),
        }

    def decide(self, chunk_id: str, choice: str | None = None) -> dict[str, Any]:
        """Submit a decision at the held node — a runner-config gate parks the chunk.

        ``choice`` is accepted for drive-body symmetry but is not part of the wire
        submission (see ``DecideBody``) — unused here, cosmetic."""
        self._apply_delay(chunk_id)
        held = self._held.get(chunk_id)
        if held is None:
            return {"drove": False, "reason": f"chunk {chunk_id} not claimed by this driver"}
        body: dict[str, Any] = {
            "from_node_id": held.from_node_id,
            "epoch": held.epoch,
            "artifacts": [],
        }
        if held.route_token is not None:
            body["route_token"] = held.route_token
        status, response = self._gw.submit_decision(chunk_id, body)
        return {
            "drove": True,
            "status": status,
            "response": response,
            "headers": self._gw.last_response_headers(),
        }

    def ask(
        self,
        chunk_id: str,
        *,
        question: str,
        options: list[str] | None = None,
        harness_id: str | None = None,
    ) -> dict[str, Any]:
        """Push a ``question.asked`` fact via ``/events`` — mints a pollable question
        hub-side. ``harness_id`` defaults to Claude Code when omitted (``None``) —
        the one place that default is applied; callers pass what they received through."""
        self._apply_delay(chunk_id)
        held = self._held.get(chunk_id)
        if held is None:
            return {"drove": False, "reason": f"chunk {chunk_id} not claimed by this driver"}
        question_id = f"mock-question-{uuid.uuid4().hex[:24]}"
        self._runner_seq += 1
        payload = {
            "question_id": question_id,
            "chunk_id": chunk_id,
            "session_id": f"mock-session-{chunk_id}",
            "harness_id": harness_id if harness_id is not None else CLAUDE_CODE_HARNESS_ID,
            "epoch": held.epoch,
            "question": question,
            "options": options or [],
            "asked_at": self._clock.now().isoformat(),
        }
        status, response = self._gw.push_facts(
            {
                "facts": [{"seq": self._runner_seq, "kind": QUESTION_ASKED, "payload": payload}],
            }
        )
        return {
            "drove": True,
            "question_id": question_id,
            "status": status,
            "response": response,
            "headers": self._gw.last_response_headers(),
        }

    def push_transcript(
        self,
        chunk_id: str,
        *,
        segment_id: str = "sg_mock",
        turns: list[dict[str, Any]] | None = None,
        final: bool = False,
        record_truncated: bool = False,
        harness_id: str | None = None,
    ) -> dict[str, Any]:
        """Push one transcript segment record via ``/transcripts`` —
        the transcript lane's counterpart to ``ask``'s ``/events`` push, letting a
        hub-service test drive a transcript push from a mock runner rather than a raw
        client. ``harness_id`` defaults to Claude Code when omitted, like :meth:`ask`."""
        self._apply_delay(chunk_id)
        held = self._held.get(chunk_id)
        if held is None:
            return {"drove": False, "reason": f"chunk {chunk_id} not claimed by this driver"}
        self._transcript_seq += 1
        turn_list = turns or [_placeholder_turn(self._clock.now().isoformat())]
        record = {
            "seq": self._transcript_seq,
            "segment_id": segment_id,
            "chunk_id": chunk_id,
            "node_id": held.from_node_id,
            "epoch": held.epoch,
            "spawn_generation": 1,
            "turn_range_start": 0,
            "turn_range_end": len(turn_list) - 1,
            "final": final,
            "harness_id": harness_id if harness_id is not None else CLAUDE_CODE_HARNESS_ID,
            "normalizer_version": "mock/1",
            "harness_version": None,
            "record_truncated": record_truncated,
            "turns": turn_list,
        }
        status, response = self._gw.push_transcripts({"records": [record]})
        return {
            "drove": True,
            "status": status,
            "response": response,
            "headers": self._gw.last_response_headers(),
        }

    def poll_answer(self, question_id: str) -> dict[str, Any]:
        """``GET /questions/{id}`` — the runner's answer poll."""
        self._apply_delay(None)
        status, response = self._gw.get_question(question_id)
        return self._observed(status, response)

    def pause(self, by: str = "operator", reason: str | None = None) -> dict[str, Any]:
        """Push a runner-scoped ``runner.locally_paused`` fact via ``/events`` (no
        ``chunk_id``)."""
        self._apply_delay(None)
        self._runner_seq += 1
        payload: dict[str, Any] = {"at": self._clock.now().isoformat(), "by": by}
        if reason is not None:
            payload["reason"] = reason
        status, response = self._gw.push_facts(
            {
                "facts": [{"seq": self._runner_seq, "kind": RUNNER_LOCALLY_PAUSED, "payload": payload}],
            }
        )
        return self._observed(status, response)

    def resume(self, by: str = "operator") -> dict[str, Any]:
        """Push a runner-scoped ``runner.locally_resumed`` fact via ``/events`` (no
        ``chunk_id``)."""
        self._apply_delay(None)
        self._runner_seq += 1
        payload: dict[str, Any] = {"at": self._clock.now().isoformat(), "by": by}
        status, response = self._gw.push_facts(
            {
                "facts": [{"seq": self._runner_seq, "kind": RUNNER_LOCALLY_RESUMED, "payload": payload}],
            }
        )
        return self._observed(status, response)

    def report_event(
        self,
        *,
        severity: str,
        kind: str,
        message: str,
        chunk_id: str | None = None,
        lease_id: str | None = None,
        node_name: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Push one ``event.recorded`` operational-event fact via ``/events``.

        ``chunk_id`` is optional — a runner-scoped event names none, exactly like
        ``pause``/``resume``. Not fence-advancing, so no held lease is required."""
        self._apply_delay(chunk_id)
        self._runner_seq += 1
        payload: dict[str, Any] = {"severity": severity, "kind": kind, "message": message}
        if chunk_id is not None:
            payload["chunk_id"] = chunk_id
        if lease_id is not None:
            payload["lease_id"] = lease_id
        if node_name is not None:
            payload["node_name"] = node_name
        if detail is not None:
            payload["detail"] = detail
        status, response = self._gw.push_facts(
            {
                "facts": [{"seq": self._runner_seq, "kind": EVENT_RECORDED, "payload": payload}],
            }
        )
        return {
            "drove": True,
            "status": status,
            "response": response,
            "headers": self._gw.last_response_headers(),
        }

    def report_external_usage(
        self,
        *,
        slug: Any,
        sampled_at: str,
        windows: list[dict[str, Any]],
        name: str | None = None,
    ) -> dict[str, Any]:
        """Push one ``external_subscription_usage.sampled`` fact via ``/events``,
        per-slug — the driven counterpart to a real runner's own
        tick-scheduled sample, so a test can land an arbitrary slug's usage without
        waiting on a cadence. Runner-scoped, like ``report_event``: no chunk_id/lease_id,
        no held lease required."""
        self._apply_delay(None)
        self._runner_seq += 1
        payload: dict[str, Any] = {"slug": slug, "sampled_at": sampled_at, "windows": windows}
        if name is not None:
            payload["name"] = name
        status, response = self._gw.push_facts(
            {
                "facts": [{"seq": self._runner_seq, "kind": EXTERNAL_SUBSCRIPTION_USAGE_SAMPLED, "payload": payload}],
            }
        )
        return {
            "drove": True,
            "status": status,
            "response": response,
            "headers": self._gw.last_response_headers(),
        }

    def report_external_usage_miss(
        self,
        *,
        slug: Any,
        missed_at: str,
        reason: str,
        name: str | None = None,
    ) -> dict[str, Any]:
        """Push one ``external_subscription_usage.missed`` fact via ``/events``,
        per-slug — the sibling drive verb to :meth:`report_external_usage` for the miss
        half of a sample attempt. Runner-scoped, like it: no chunk_id/lease_id, no held
        lease required. ``reason`` only crosses — never a token, a refresh token, or a path."""
        self._apply_delay(None)
        self._runner_seq += 1
        payload: dict[str, Any] = {"slug": slug, "missed_at": missed_at, "reason": reason}
        if name is not None:
            payload["name"] = name
        status, response = self._gw.push_facts(
            {
                "facts": [{"seq": self._runner_seq, "kind": EXTERNAL_SUBSCRIPTION_USAGE_MISSED, "payload": payload}],
            }
        )
        return {
            "drove": True,
            "status": status,
            "response": response,
            "headers": self._gw.last_response_headers(),
        }

    # -- internals ---------------------------------------------------------

    def _advance(self, chunk_id: str, body: dict[str, Any]) -> None:
        """On a NEXT apply-response, move the held lease to the next node and re-fence."""
        held = self._held.get(chunk_id)
        if held is None:
            return
        if body.get("outcome") == "next" and body.get("next_envelope"):
            nxt = body["next_envelope"]
            held.from_node_id = nxt.get("node", {}).get("node_id", held.from_node_id)
            held.epoch = int(nxt.get("epoch", 0)) + 1
            self._report_lease(held, shell=nxt.get("node", {}).get("mode") == "shell")
        elif held.lease_id and body.get("outcome") in ("failure", "parked_at_gate"):
            return
        else:
            self._held.pop(chunk_id, None)  # hub-node / done / failure — the tenure is over

    def _report_lease(self, held: Held, *, shell: bool) -> None:
        """Advance the hub's fence for the held chunk with a ``lease.minted`` fact via
        ``/events``. Never lever-distorted (pinned by tests/test_pin_mock.py)."""
        payload: dict[str, Any] = {"chunk_id": held.chunk_id, "epoch": held.epoch}
        held.lease_id = uuid.uuid4().hex if shell else None
        if held.lease_id:
            payload["lease_id"] = held.lease_id
        self._push_fact(LEASE_MINTED, self._stamped(held, payload))

    @staticmethod
    def _stamped(held: Held, payload: dict[str, Any]) -> dict[str, Any]:
        """``payload`` carrying the held claim's own route token — always, never
        lever-controlled — when the claim returned one."""
        if held.route_token is None:
            return payload
        return {**payload, "route_token": held.route_token}

    def _push_fact(self, kind: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Push one fact on the fact lane's next sequence number."""
        self._runner_seq += 1
        return self._gw.push_facts({"facts": [{"seq": self._runner_seq, "kind": kind, "payload": payload}]})

    def _apply_delay(self, chunk_id: str | None) -> None:
        lever = self._levers.find(RunnerLever.DELAY.value, chunk_id)
        if lever is not None:
            self._levers.consume(lever)
            time.sleep(int(lever.payload.get("ms", 0)) / 1000.0)

    def _pull(self, kind: RunnerLever, chunk_id: str) -> bool:
        lever = self._levers.find(kind.value, chunk_id)
        if lever is None:
            return False
        self._levers.consume(lever)
        return True
