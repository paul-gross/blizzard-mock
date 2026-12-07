"""A chunk's delivery rows: each pull request's commit, marker and landing, and each bounce, as the land node leaves
them.

Every open or merged pull request gets a ``git_commit`` artifact, unless a declared one covers it, and its
``delivery-pr/`` marker; a merged one also gets its ``merged/`` marker and its ``delivery_repo_landed`` row, with no
``repository_id``, since its project's link to the repository may be newer than the landing. A chunk with a landing
that is not ``done`` gets the closure outcome a hub with close writes off leaves: ``skipped`` for each forge issue.
"""

import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from blizzard_mock.clock import FixedClock

from ....facts import FactRow
from ....hub.artifact_seed import ASSET, GIT_COMMIT, compose_artifact
from ....hub.bounce_seed import compose_bounce
from ....hub.lease_seed import HUB_RUNNER_ID, compose_lease_rows
from ....ids import ARTIFACT_PREFIX
from ...graph_structure import LAND_ACTION
from ...models import Chunk, Done
from ..snapshot import HUB_SOURCE
from ..timeline import HUB, Timeline, Visit
from .epochs import PlacedBounce
from .planning import POLL_TIMEOUT

#: The reason the hub records on a closure it skips for a work source with no closer bound.
NO_CLOSER_REASON = "no closer bound for source"
#: What the land node answers while it waits on a pull request's checks.
PENDING = "pending"
BOUNCE_ENVELOPE = "bounce-envelope"


@dataclass(frozen=True)
class PullFacts:
    """One declared pull request as the forge holds it: its repository's slug and ``owner/repo``, and the number and
    branch head the forge returned."""

    index: int
    slug: str
    repo: str
    branch: str
    state: str
    number: int
    head_sha: str
    api_base: str

    @property
    def origin(self) -> str:
        """The repository's origin URL, under its forge record's ``api_base``, as the hub matches a commit's host."""
        return f"{self.api_base}/{self.repo}.git"

    @property
    def url(self) -> str:
        return f"{self.api_base}/{self.repo}/pull/{self.number}"


def _rng(chunk_id: str, label: str) -> random.Random:
    return random.Random(f"{chunk_id}/{label}")


def _lands(timeline: Timeline) -> list[Visit]:
    return [visit for visit in timeline.visits if visit.node.action == LAND_ACTION]


def landed_at(chunk: Chunk, pull: PullFacts, timeline: Timeline) -> datetime | None:
    """When a merged pull request landed: its own ``at``, else when its chunk left its last land visit, else when it
    entered it."""
    if pull.state != "merged":
        return None
    declared = chunk.pull_requests[pull.index].at
    if declared is not None:
        return timeline.resolve(declared)
    lands = _lands(timeline)
    if not lands:
        return None
    last = lands[-1]
    return last.exit.at if last.exit is not None else last.entered


def _land_visit(timeline: Timeline, at: datetime | None) -> Visit | None:
    """The land visit a fact dated ``at`` was made in: the last entered by then, else the last of all."""
    lands = _lands(timeline)
    if at is not None:
        before = [visit for visit in lands if visit.entered <= at]
        if before:
            return before[-1]
    return lands[-1] if lands else None


def _commit_visit(timeline: Timeline, land: Visit) -> Visit:
    """Where a pull request's commit was declared: the last runner visit before its land visit, else that visit."""
    earlier = [visit for visit in timeline.visits if visit.entered < land.entered and visit.owner != HUB]
    return earlier[-1] if earlier else land


def covering(chunk: Chunk, pulls: Sequence[PullFacts]) -> dict[int, PullFacts]:
    """The pull request each declared ``git_commit`` artifact names, by the artifact's index."""
    by_branch = {(pull.slug, pull.branch): pull for pull in pulls}
    return {
        index: by_branch[(str(artifact.repo), str(artifact.branch))]
        for index, artifact in enumerate(chunk.artifacts)
        if artifact.kind == GIT_COMMIT and (str(artifact.repo), str(artifact.branch)) in by_branch
    }


def commit_artifact(chunk_id: str, visit: Visit, name: str, pull: PullFacts, seq: int, label: str) -> FactRow:
    return compose_artifact(
        chunk_id=chunk_id,
        node_id=visit.node.node_id,
        node_name=visit.node.name,
        epoch=visit.epoch,
        name=name,
        kind=GIT_COMMIT,
        seq=seq,
        clock=FixedClock(visit.entered),
        rng=_rng(chunk_id, f"{ARTIFACT_PREFIX}/{label}"),
        repo=pull.repo,
        forge=pull.origin,
        branch=pull.branch,
        commit=pull.head_sha,
    )


def _asset(
    chunk_id: str, visit_node: tuple[str, str], epoch: int, name: str, content: str, at: datetime, seq: int
) -> FactRow:
    node_id, node_name = visit_node
    return compose_artifact(
        chunk_id=chunk_id,
        node_id=node_id,
        node_name=node_name,
        epoch=epoch,
        name=name,
        kind=ASSET,
        seq=seq,
        clock=FixedClock(at),
        rng=_rng(chunk_id, f"{ARTIFACT_PREFIX}/{name}/{epoch}"),
        content=content,
    )


def _envelope(bounce: PlacedBounce, pulls: Sequence[PullFacts], landings: Mapping[int, datetime]) -> str:
    """The land node's kick-back envelope for the bounce, naming each pull request not landed by then."""
    unlanded = [
        {
            "repo": pull.repo,
            "branch": pull.branch,
            "commit": pull.head_sha,
            "pr": {"number": pull.number, "url": pull.url},
        }
        for pull in pulls
        if pull.state in ("open", "merged") and not (pull.index in landings and landings[pull.index] <= bounce.at)
    ]
    timed_out = bounce.cause == POLL_TIMEOUT
    diagnostic = f"hub node `{bounce.node.name}` exceeded its poll_timeout awaiting `{PENDING}`" if timed_out else None
    action = None if timed_out else {"name": LAND_ACTION, "choice": bounce.cause, "log_artifact": None}
    return json.dumps(
        {
            "cause": bounce.cause,
            "detail": diagnostic or "",
            "diagnostic": diagnostic,
            "unlanded": unlanded,
            "action": action,
        },
        ensure_ascii=False,
    )


def delivery_rows(
    chunk: Chunk,
    chunk_id: str,
    timeline: Timeline,
    bounces: Sequence[PlacedBounce],
    pulls: Sequence[PullFacts],
    refs: Sequence[tuple[str, str]],
    seq: int,
) -> list[FactRow]:
    """Every delivery row of one chunk the apply creates; its artifacts take ``seq`` onward."""
    rows: list[FactRow] = []
    covered = {(pull.slug, pull.branch) for pull in covering(chunk, pulls).values()}
    landings = {pull.index: at for pull in pulls if (at := landed_at(chunk, pull, timeline)) is not None}
    for pull in pulls:
        if pull.state not in ("open", "merged"):
            continue
        land = _land_visit(timeline, landings.get(pull.index))
        if land is None:
            continue
        if (pull.slug, pull.branch) not in covered:
            visit = _commit_visit(timeline, land)
            rows.append(commit_artifact(chunk_id, visit, pull.repo, pull, seq, f"commit/{pull.repo}"))
            seq += 1
        marker = json.dumps({"repo": pull.repo, "number": pull.number, "url": pull.url})
        node = (land.node.node_id, land.node.name)
        rows.append(
            _asset(chunk_id, node, land.epoch, f"delivery-pr/{pull.repo}/{pull.number}", marker, land.entered, seq)
        )
        seq += 1
        at = landings.get(pull.index)
        if at is not None:
            rows.append(_asset(chunk_id, node, land.epoch, f"merged/{pull.repo}", pull.head_sha, at, seq))
            seq += 1
            rows.append(
                FactRow(
                    "delivery_repo_landed",
                    {
                        "chunk_id": chunk_id,
                        "repo": pull.repo,
                        "commit_hash": pull.head_sha,
                        "repository_id": None,
                        "landed_at": at,
                    },
                )
            )
    for bounce in bounces:
        envelope = _envelope(bounce, pulls, landings)
        if bounce.own:
            rows += compose_lease_rows(
                chunk_id=chunk_id, epoch=bounce.epoch, runner_id=HUB_RUNNER_ID, minted_at=bounce.at
            )
        rows.append(
            compose_bounce(
                chunk_id=chunk_id, epoch=bounce.epoch, recorded_at=bounce.at, cause=bounce.cause, envelope=envelope
            )
        )
        node = (bounce.node.node_id, bounce.node.name)
        rows.append(_asset(chunk_id, node, bounce.epoch, BOUNCE_ENVELOPE, envelope, bounce.at, seq))
        seq += 1
    if landings and not isinstance(chunk, Done):
        first = min(landings.values())
        rows += [_skipped(chunk_id, source, ref, first) for source, ref in refs]
    return rows


def _skipped(chunk_id: str, source: str, ref: str, at: datetime) -> FactRow:
    """A work item's closure outcome on a landing the chunk is not done with: ``skipped`` for a forge issue, as a hub
    with close writes off leaves it, and a pending intent for a hub item, whose closer the hub always binds."""
    if source == HUB_SOURCE:
        return FactRow(
            "close_intents",
            {"chunk_id": chunk_id, "source": source, "ref": ref, "enqueued_at": at, "retired_at": None},
        )
    return FactRow(
        "work_item_closures",
        {
            "chunk_id": chunk_id,
            "source": source,
            "ref": ref,
            "outcome": "skipped",
            "reason": NO_CLOSER_REASON,
            "recorded_at": at,
        },
    )
