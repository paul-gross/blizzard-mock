"""The edge states the starter world holds, one named entry each, read through the env's public surfaces."""

from __future__ import annotations

import subprocess
import tomllib
from collections.abc import Callable
from datetime import datetime, timedelta
from functools import cached_property
from pathlib import Path
from typing import Any

import httpx2 as httpx

STATUSES = (
    "not_ready",
    "ready",
    "running",
    "delivering",
    "paused",
    "waiting_on_human",
    "needs_human",
    "done",
    "stopped",
)
REPOS = ("toy-api", "toy-web", "billing-service")
#: A name this long fits no column of the board.
OVERFLOWS = 140

Row = dict[str, Any]


class World:
    """One read of a starter env; each surface is fetched once, on first use."""

    def __init__(self, env: dict[str, str], runner_url: str) -> None:
        self.env = env
        host_file = Path(env["BZ_RUNNER_RUNTIME"]) / "blizzard-host.toml"
        self.runner_id: str = tomllib.loads(host_file.read_text())["runner"][0]["id"]
        self.runner_url = f"{runner_url}/runners/{self.runner_id}"

    def hub(self, path: str) -> Any:
        return self._read(self.env["BZ_HUB_URL"] + path)

    def forge(self, path: str) -> Any:
        return self._read(self.env["BZ_FORGE_URL"] + path, {"Authorization": "token mock-forge-token"})

    def runner(self, path: str) -> Any:
        return self._read(self.runner_url + path)

    @staticmethod
    def _read(url: str, headers: dict[str, str] | None = None) -> Any:
        response = httpx.get(url, headers=headers or {}, trust_env=False, timeout=30)
        assert response.status_code == 200, (url, response.status_code, response.text[:500])
        return response.json()

    @cached_property
    def chunks(self) -> list[Row]:
        """Each chunk's list row, overlaid with its detail and carrying its work items."""
        return [
            {
                **row,
                **self.hub(f"/api/chunks/{row['chunk_id']}"),
                "items": self.hub(f"/api/chunks/{row['chunk_id']}/work-items")["items"],
            }
            for row in self.hub("/api/chunks")["chunks"]
        ]

    @cached_property
    def runners(self) -> list[Row]:
        return self.hub("/api/runners?include_retired=true")["runners"]

    @cached_property
    def hosts(self) -> list[Row]:
        return self.hub("/api/hosts")["hosts"]

    @cached_property
    def members(self) -> list[Row]:
        return self.hub("/api/members")

    @cached_property
    def invitations(self) -> list[Row]:
        return self.hub("/api/invitations")["invitations"]

    @cached_property
    def projects(self) -> list[Row]:
        return self.hub("/api/config/export?version=3")["projects"]

    @cached_property
    def cadences(self) -> list[Row]:
        return self.hub("/api/cadences")

    @cached_property
    def events(self) -> list[Row]:
        return self.hub("/api/events?limit=200")["events"]

    @cached_property
    def urgencies(self) -> list[Row]:
        return self.hub("/api/urgencies")["urgencies"]

    @cached_property
    def proposals(self) -> list[Row]:
        return self.hub("/api/garden-proposals")["proposals"]

    @cached_property
    def issues(self) -> dict[str, list[Row]]:
        return {
            repo: [
                {
                    **issue,
                    "thread": self.forge(f"/repos/blizzard/{repo}/issues/{issue['number']}/comments?per_page=100"),
                }
                for issue in self.forge(f"/repos/blizzard/{repo}/issues?state=all&per_page=100")
                if "pull_request" not in issue
            ]
            for repo in REPOS
        }

    @cached_property
    def pulls(self) -> dict[str, list[Row]]:
        return {repo: self.forge(f"/repos/blizzard/{repo}/pulls?state=all&per_page=100") for repo in REPOS}

    @cached_property
    def dashboard(self) -> Row:
        return self.runner("/api/dashboard")

    @cached_property
    def transcripts(self) -> list[Row]:
        """Every transcript the env's runner serves, with its turns."""
        return [
            self.runner(f"/api/chunks/{chunk['chunk_id']}/transcripts/{segment['segment_id']}")
            for chunk in self.chunks
            if chunk["runner_id"] == self.runner_id
            for segment in self.runner(f"/api/chunks/{chunk['chunk_id']}/transcripts")["segments"]
        ]

    def billing_history(self) -> list[str]:
        origin = Path(self.env["BZ_FORGE_REPOS_DIR"]) / "blizzard" / "billing-service.git"
        log = subprocess.run(
            ["git", "-C", str(origin), "log", "--format=%s", "main"], capture_output=True, text=True, check=True
        )
        return log.stdout.splitlines()


def _titles(world: World) -> list[str]:
    return [item["title"] for chunk in world.chunks for item in chunk["items"]]


def _questions(chunk: Row) -> list[Row]:
    return [question for question in chunk["questions"] if not question["answered"]]


def _decision(world: World, *, imposed: bool) -> bool:
    return any(
        c["status"] == "waiting_on_human"
        and c["decision"] is not None
        and bool(c["decision"]["imposed_by_runner_id"]) is imposed
        for c in world.chunks
    )


def _escalated(cause: str) -> Callable[[World], bool]:
    return lambda world: any(
        c["status"] == "needs_human" and c["escalation"] and c["escalation"]["cause"] == cause for c in world.chunks
    )


def _causes(chunk: Row) -> list[str]:
    return [bounce["cause"] for bounce in chunk["bounces"]]


def _blocked_checks(world: World) -> list[Row]:
    return [
        pull
        for repo, pulls in world.pulls.items()
        for pull in pulls
        if pull["state"] == "open"
        and world.forge(f"/repos/blizzard/{repo}/pulls/{pull['number']}")["mergeable_state"] == "blocked"
    ]


def _generated_usage(world: World) -> bool:
    return any(
        c["escalation"]
        and c["escalation"]["cause"] == "spend-cap"
        # One row each quarter hour across six hours.
        and len(c["usage"]) == 24
        for c in world.chunks
    )


def _seeded(world: World) -> list[Row]:
    """The runner records other than the env's own, which is there without any fixture."""
    return [r for r in world.runners if r["runner_id"] != world.runner_id]


def _last_seen(world: World, connection: str) -> list[datetime]:
    return [datetime.fromisoformat(r["last_seen_at"]) for r in _seeded(world) if r["connection"] == connection]


def _offline_eight_hours(world: World) -> bool:
    """An online record is last seen at the apply instant, so it dates the offline ones."""
    applied = max(_last_seen(world, "online"), default=None)
    return applied is not None and any(
        timedelta(hours=7, minutes=55) < applied - at < timedelta(hours=8, minutes=5)
        for at in _last_seen(world, "offline")
    )


def _subscriptions(world: World) -> list[Row]:
    return [s for r in world.runners for s in r["subscriptions"]]


def _parked_ask(world: World) -> bool:
    asking = {c["chunk_id"] for c in world.chunks if c["status"] == "waiting_on_human"}
    return any(ask["chunk_id"] in asking for ask in world.dashboard["asks"]["items"])


def _taken_over(world: World) -> bool:
    escalated = {item["chunk_id"] for item in world.dashboard["escalations"]["items"]}
    return any(item["chunk_id"] in escalated for item in world.dashboard["takeovers"]["items"])


def _transcript(*, final: bool) -> Callable[[World], bool]:
    return lambda world: any(t["final"] is final and t["turns"] for t in world.transcripts)


def _linked_subagent(world: World) -> bool:
    turns: list[Row] = [turn for t in world.transcripts for turn in t["turns"]]
    return any(turn["sidechain"] and turn["sidechain"]["link"] == "agent-id" for turn in turns)


def _role(role: str) -> Callable[[World], bool]:
    return lambda world: any(member["role"] == role for member in world.members)


def _weekly(world: World) -> bool:
    return any(
        len({chore["routine"] for chore in cadence["chores"]}) == 2 and cadence["schedule"]["cron"].split()[4] != "*"
        for cadence in world.cadences
    )


def _closed_as(kind: str | None, outcome: str | None = None) -> Callable[[World], bool]:
    def found(world: World) -> bool:
        closures = [p["closure"] for p in world.proposals]
        if kind is None:
            return None in closures
        return any(c and c["closure"] == kind and (outcome is None or c["item_outcome"] == outcome) for c in closures)

    return found


def _never_ingested(world: World) -> bool:
    held = {ref["label"] for chunk in world.chunks for ref in chunk["work_refs"]}
    return any(
        issue["state"] == "open" and f"{repo}#{issue['number']}" not in held
        for repo in ("toy-api", "toy-web")
        for issue in world.issues[repo]
    )


def _event(kind: str) -> Callable[[World], bool]:
    return lambda world: any(event["kind"] == kind for event in world.events)


def _long_artifact(world: World) -> bool:
    return any(len(a["name"]) >= OVERFLOWS for c in world.chunks for a in c["artifacts"])


CENSUS: dict[str, Callable[[World], bool]] = {
    **{
        f"chunk status: {status}": lambda world, status=status: any(c["status"] == status for c in world.chunks)
        for status in STATUSES
    },
    "chunk shape: two work refs on one chunk": lambda w: any(len(c["work_refs"]) == 2 for c in w.chunks),
    "chunk shape: one chunk across two repositories": lambda w: any(
        len({p["repo"] for p in c["open_prs"]} | {r["repo"] for r in c["landed_repos"]}) == 2 for c in w.chunks
    ),
    "chunk shape: a blocked chunk behind a prerequisite": lambda w: any(c["blocked"] for c in w.chunks),
    "chunk shape: a hub-authored work item": lambda w: any(
        ref["source"] == "hub" for c in w.chunks for ref in c["work_refs"]
    ),
    "chunk shape: a 200-character title": lambda w: any(len(title) == 200 for title in _titles(w)),
    "chunk shape: a non-ASCII title": lambda w: any(not title.isascii() for title in _titles(w)),
    "chunk shape: three urgencies": lambda w: len({c["urgency"]["slug"] for c in w.chunks if c["urgency"]}) == 3,
    "chunk shape: a custom urgency with an emoji": lambda w: any(
        u["slug"] != "standard" and u["emoji"] for u in w.urgencies
    ),
    "waiting: an open question with options": lambda w: any(q["options"] for c in w.chunks for q in _questions(c)),
    "waiting: three open questions on one chunk": lambda w: any(len(_questions(c)) == 3 for c in w.chunks),
    "waiting: an answered question not yet delivered": lambda w: any(
        q["answered"] and not q["delivered"] for c in w.chunks for q in c["questions"]
    ),
    "a live route holding two environments in its runner's bound workspace": lambda w: any(
        c["environment_count"] == c["environments_wanted"] == len(c["route"]["environment_ids"]) == 2
        and c["workspace_id"] == "rack-a-ws"
        for c in w.chunks
    ),
    "running: a delivered answer": lambda w: any(
        c["status"] == "running" and q["delivered"] for c in w.chunks for q in c["questions"]
    ),
    "waiting: a graph-declared human gate": lambda w: _decision(w, imposed=False),
    "waiting: a runner-imposed gate": lambda w: _decision(w, imposed=True),
    **{
        f"needs human: {cause}": _escalated(cause)
        for cause in ("retries-exhausted", "spend-cap", "forge-auth", "bounce-cap")
    },
    "delivery: open pull requests with checks pending": lambda w: len(_blocked_checks(w)) >= 2,
    "delivery: a merged pull request": lambda w: any(p["merged"] for pulls in w.pulls.values() for p in pulls),
    "delivery: two conflict bounces on one chunk": lambda w: any(
        _causes(c) == ["conflict", "conflict"] for c in w.chunks
    ),
    "delivery: failed-check bounces": lambda w: any("failure" in _causes(c) for c in w.chunks),
    "delivery: one repository landed, the other waiting on checks": lambda w: any(
        c["status"] == "delivering" and len(c["landed_repos"]) == 1 and len(c["open_prs"]) == 1 for c in w.chunks
    ),
    "cost: exact cost": lambda w: any(c["cost"]["cost_usd"] and not c["cost"]["cost_partial"] for c in w.chunks),
    "cost: a cost-partial chunk": lambda w: any(
        c["cost"]["cost_partial"] and any(row["cost_usd"] is None for row in c["usage"]) for c in w.chunks
    ),
    "cost: six hours of generated usage behind a spend cap": _generated_usage,
    "runners: online": lambda w: any(r["connection"] == "online" for r in _seeded(w)),
    "runners: offline 8 h": _offline_eight_hours,
    "runners: never connected": lambda w: any(r["connection"] == "never_connected" for r in w.runners),
    "runners: fleet-paused": lambda w: any(r["hub_paused"] for r in w.runners),
    "runners: locally paused with a reason": lambda w: any(
        r["locally_paused"] and r["locally_paused_reason"] for r in w.runners
    ),
    "runners: retired": lambda w: any(r["retired"] for r in w.runners),
    "runners: two sharing a name": lambda w: len({r["runner_name"] for r in w.runners}) < len(w.runners),
    "runners: a host with two runners": lambda w: any(len(h["runner_ids"]) == 2 for h in w.hosts),
    "runners: a subscription at 96%": lambda w: any(
        window["utilization_pct"] == 96.0 for s in _subscriptions(w) for window in s["windows"]
    ),
    "runners: a usage sample miss": lambda w: any(s["miss_reason"] for s in _subscriptions(w)),
    "runners: a declared empty roster": lambda w: any(r["declared_subscriptions"] == [] for r in w.runners),
    "runners: a declining lever": lambda w: any(r["declining"] for r in w.runners),
    "runners: a name longer than any column": lambda w: any(len(r["runner_name"]) >= OVERFLOWS for r in w.runners),
    "runner panel: a lease parked on an open ask": _parked_ask,
    "runner panel: an escalated lease under an open takeover": _taken_over,
    "runner panel: a finalized transcript": _transcript(final=True),
    "runner panel: an open transcript": _transcript(final=False),
    "runner panel: a subagent linked to its spawning turn": _linked_subagent,
    "people: an admin": _role("admin"),
    "people: a contributor": _role("contributor"),
    "people: a guest": _role("guest"),
    "people: an open invitation": lambda w: any(i["state"] == "live" for i in w.invitations),
    "gardening: two routines on a weekly cadence": _weekly,
    "gardening: an open proposal": _closed_as(None),
    "gardening: a passed proposal": _closed_as("passed"),
    "gardening: a proposal accepted and minted": _closed_as("accepted", "minted"),
    "gardening: a proposal accepted and declined": _closed_as("accepted", "declined"),
    "forge: issues never ingested": _never_ingested,
    "forge: a closed-as-not-planned issue": lambda w: any(
        i["state_reason"] == "not_planned" for issues in w.issues.values() for i in issues
    ),
    "forge: a 14-comment thread": lambda w: any(len(i["thread"]) == 14 for issues in w.issues.values() for i in issues),
    "forge: labels": lambda w: all(w.forge(f"/repos/blizzard/{repo}/labels") for repo in REPOS),
    "forge: a second project's repository with real history": lambda w: len(w.billing_history()) == 4,
    "event log: all three severities": lambda w: {e["severity"] for e in w.events} >= {"info", "warning", "critical"},
    **{
        f"event log: {kind}": _event(kind)
        for kind in ("worker-lost", "needs-human", "forge-rate-limited", "flow-landed")
    },
    # The four written-out events carry the same marker as the generated ones.
    "event log: 30 generated rows": lambda w: sum("fixture_event" in (e["detail"] or {}) for e in w.events) == 34,
    "overflow: a runner name": lambda w: any(len(r["runner_name"]) >= OVERFLOWS for r in w.runners),
    "overflow: a custom node name": lambda w: any(len(c["current_node_name"] or "") >= OVERFLOWS for c in w.chunks),
    "overflow: an artifact name": _long_artifact,
    "artifacts: from two steps of one chunk": lambda w: any(
        {a["node_name"] for a in c["artifacts"]} >= {"build", "review"} for c in w.chunks
    ),
}


def missing(world: World) -> list[str]:
    return [state for state, found in CENSUS.items() if not found(world)]
