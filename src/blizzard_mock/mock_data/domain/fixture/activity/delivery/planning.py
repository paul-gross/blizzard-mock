"""Planning a chunk's delivery: the step-3 refusals, and each pull request expanded into its forge seed item.

A *land node* is a graph node whose hub action is :data:`~...graph_structure.LAND_ACTION`. Each refusal yields the path
of the field at fault in its chunk."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Protocol

from ....hub.artifact_seed import GIT_COMMIT
from ...application import Difference
from ...backlog import BATCH_ITEMS, ForgeItem, SeedResult, pack
from ...fillers.text import generate_text
from ...graph_structure import DEFAULT_BOUNCE_CAP, LAND_ACTION, GraphNode, GraphStructure
from ...models import Chunk, Delivering, Done, NeedsHuman, PullRequest
from ..timeline import Timeline, TimelineRefusal, instant

Path = tuple[str | int, ...]

#: A pull request's checks still running, and what the land node answers while it waits on them.
PENDING = "pending"
#: The cause a land node records when its poll times out, beside its own choices.
POLL_TIMEOUT = "poll-timeout"
#: The landing policy that lands through no pull request.
FAST_FORWARD = "fast-forward"
#: The author of a pull request, and of its default commit; every apply sends the same one.
PULL_AUTHOR = "blizzard-fixture"
#: The body of a pull request that declares none.
DEFAULT_BODY = ""
#: The message of the one commit a pull request that declares none is written with.
DEFAULT_COMMIT_MESSAGE = "Fixture change"


def default_commit_path(chunk_key: str) -> str:
    """The file the default commit of ``chunk_key``'s pull requests touches."""
    return f".blizzard-fixture/{chunk_key}"


def pull_key(chunk_key: str, repo: str) -> str:
    """A pull request's forge seed key: its chunk key and ``owner/repo``. It holds a ``/``, which no fixture key can
    spell, so it never meets an issue's key in the repository's one seed-key namespace."""
    return f"{chunk_key}/{repo}"


class DeliveryRefusal(ValueError):
    """A delivery field the hub would not hold; ``path`` locates it in its chunk."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path = path


class Places(Protocol):
    """The repositories, projects and people a chunk's delivery fields resolve against, declared first."""

    def repository(self, slug: str) -> str | None:
        """The repository's ``owner/repo``."""
        ...

    def base_branch(self, project: str, slug: str) -> str | None:
        """The branch the project lands the repository on: its own override, else the repository's base branch."""
        ...

    def landing_policy(self, slug: str) -> str:
        """The repository's landing policy, the hub's default when it names none."""
        ...

    def linked_repositories(self, project: str) -> frozenset[str] | None:
        """The slugs of the repositories linked to the project."""
        ...

    def api_base(self, slug: str) -> str | None:
        """The ``api_base`` of the forge record the repository lives on."""
        ...

    def username(self, key: str) -> str | None: ...


@dataclass(frozen=True)
class PlannedPull:
    """One declared pull request, expanded: ``item`` is its forge seed item, ``batch`` the check request it rode.

    ``held`` is the forge's answer when it already holds the seed key, carrying the number and ``head_sha`` the store
    rows name; ``None`` for a pull request the forge lacks or whose repository the apply creates."""

    index: int
    slug: str
    #: ``owner/repo``.
    repo: str
    branch: str
    base: str
    state: str
    at: datetime
    item: ForgeItem = field(repr=False)
    #: The ``api_base`` of the repository's forge record, which its origin and pull request addresses are under.
    api_base: str = ""
    batch: int = 0
    held: SeedResult | None = None

    @property
    def key(self) -> str:
        return str(self.item["key"])


def bounce_capped(chunk: Chunk) -> bool:
    """Whether the chunk is escalated for crossing its land node's bounce cap."""
    return isinstance(chunk, NeedsHuman) and chunk.escalation.cause == "bounce-cap"


def static_refusals(chunk: Chunk) -> Iterator[tuple[Path, str]]:
    """The delivery refusals the chunk alone decides."""
    seen: dict[str, int] = {}
    for index, pull in enumerate(chunk.pull_requests):
        base: Path = ("pull_requests", index)
        if pull.repo in seen:
            yield (*base, "repo"), f"repository {pull.repo} already has pull request {seen[pull.repo]} of this chunk"
        seen.setdefault(pull.repo, index)
        if pull.state != "open" and pull.checks == PENDING:
            yield (*base, "checks"), f"a {pull.state} pull request has no pending checks"
        if pull.state == "closed" and isinstance(chunk, Delivering | Done):
            yield (*base, "state"), f"a {chunk.status} chunk holds no closed pull request"
        if pull.state == "open" and pull.checks == "passed":
            yield (*base, "checks"), "an open pull request's checks are pending: the land node merges one that passed"
        if pull.state == "open" and isinstance(chunk, Done):
            yield (*base, "state"), "a done chunk holds no open pull request"
    branches = {(pull.repo, pull.branch) for pull in chunk.pull_requests}
    for index, artifact in enumerate(chunk.artifacts):
        if artifact.kind != GIT_COMMIT:
            continue
        if artifact.repo is None or artifact.branch is None:
            yield ("artifacts", index), f"git_commit artifact {artifact.name} names no repository and branch"
        elif (artifact.repo, artifact.branch) not in branches:
            yield (
                ("artifacts", index, "branch"),
                f"git_commit artifact {artifact.name} names branch {artifact.branch} of {artifact.repo}, which no "
                "pull request of this chunk has",
            )


def land_nodes(structure: GraphStructure) -> tuple[GraphNode, ...]:
    return tuple(node for node in structure.nodes if node.action == LAND_ACTION)


def graph_refusals(chunk: Chunk, structure: GraphStructure, timeline: Timeline) -> Iterator[tuple[Path, str]]:
    """The delivery refusals the chunk's graph and visits decide."""
    current = timeline.current
    at_land = current is not None and current.node.action == LAND_ACTION
    visited_land = any(visit.node.action == LAND_ACTION for visit in timeline.visits)
    if isinstance(chunk, Delivering) and not at_land:
        yield ("node",), f"a delivering chunk stands at a node with action {LAND_ACTION}, not {chunk.node}"
    for index, pull in enumerate(chunk.pull_requests):
        path: Path = ("pull_requests", index, "state")
        if pull.state == "open" and not at_land:
            yield path, f"an open pull request's chunk stands at a node with action {LAND_ACTION}"
        if pull.state == "merged" and not visited_land:
            yield path, f"a merged pull request's chunk stands at, or has visited, a node with action {LAND_ACTION}"
    causes = {name for node in land_nodes(structure) for name, _ in node.choices} | {POLL_TIMEOUT}
    for index, bounce in enumerate(chunk.bounces):
        if bounce.cause not in causes:
            yield (
                ("bounces", index, "cause"),
                f"bounce cause {bounce.cause} is neither a choice of a node with action {LAND_ACTION} nor "
                f"{POLL_TIMEOUT}",
            )
    if isinstance(chunk, NeedsHuman) and bounce_capped(chunk):
        if current is None or not at_land:
            yield ("escalation", "cause"), f"a bounce-cap escalation is made at a node with action {LAND_ACTION}"
            return
        cap = current.node.bounce_cap if current.node.bounce_cap is not None else DEFAULT_BOUNCE_CAP
        escalated = timeline.resolve(chunk.escalation.at)
        count = sum(1 for bounce in chunk.bounces if timeline.resolve(bounce.at) <= escalated)
        if count <= cap:
            yield (
                ("escalation", "cause"),
                f"a bounce-cap escalation follows more than {cap} bounces at node {current.node.name}, not {count}",
            )


def landing_refusals(chunk: Chunk, timeline: Timeline) -> Iterator[tuple[Path, str]]:
    """Each merged pull request dated before its chunk first enters a land node, its bounces placed."""
    entered = [visit.entered for visit in timeline.visits if visit.node.action == LAND_ACTION]
    for index, pull in enumerate(chunk.pull_requests):
        if pull.state == "merged" and pull.at is not None and entered and timeline.resolve(pull.at) < min(entered):
            yield (
                ("pull_requests", index, "at"),
                f"a merged pull request lands no sooner than its chunk enters a node with action {LAND_ACTION}",
            )


def _repositories(chunk: Chunk, places: Places, work_repos: Sequence[str]) -> set[str]:
    """The ``owner/repo`` of each of the chunk's repositories: those it names, else its work items'."""
    if chunk.repositories:
        return {full for slug in chunk.repositories if (full := places.repository(slug)) is not None}
    return set(work_repos)


def expand(
    chunk: Chunk,
    project: str,
    places: Places,
    work_repos: Sequence[str],
    timeline: Timeline | None,
    *,
    anchor: datetime,
    seed: int,
    prefix: str,
) -> list[PlannedPull]:
    """Each of the chunk's pull requests as its forge seed item, refusing what the env's repositories would not hold.

    Raises :class:`DeliveryRefusal` for the first field at fault."""
    pulls: list[PlannedPull] = []
    linked = places.linked_repositories(project)
    for index, pull in enumerate(chunk.pull_requests):
        base_path: Path = ("pull_requests", index)
        full = places.repository(pull.repo)
        if full is None:
            raise DeliveryRefusal((*base_path, "repo"), f"unresolved repository reference {pull.repo}")
        if linked is not None and pull.repo not in linked:
            raise DeliveryRefusal((*base_path, "repo"), f"repository {pull.repo} is not linked to project {project}")
        if pull.state == "open" and places.landing_policy(pull.repo) == FAST_FORWARD:
            raise DeliveryRefusal(
                (*base_path, "repo"),
                f"repository {pull.repo} lands {FAST_FORWARD}, through no pull request, so none is held open",
            )
        branch = places.base_branch(project, pull.repo)
        if branch is None:
            raise DeliveryRefusal((*base_path, "repo"), f"repository {pull.repo} has no base branch")
        api_base = places.api_base(pull.repo)
        if api_base is None:
            raise DeliveryRefusal((*base_path, "repo"), f"repository {pull.repo} names no forge record")
        at = _at(pull, base_path, timeline, anchor)
        pulls.append(
            PlannedPull(
                index,
                pull.repo,
                full,
                pull.branch,
                branch,
                pull.state,
                at,
                _item(chunk.key, index, pull, full, branch, at, places, anchor=anchor, seed=seed, prefix=prefix),
                api_base=api_base.rstrip("/"),
            )
        )
    if isinstance(chunk, Delivering):
        covered = {item.repo for item in pulls}
        missing = sorted(_repositories(chunk, places, work_repos) - covered)
        if missing:
            raise DeliveryRefusal(("status",), f"a delivering chunk has a pull request in {', '.join(missing)}")
        if not any(item.state == "open" for item in pulls):
            raise DeliveryRefusal(("status",), "a delivering chunk has an open pull request")
    return pulls


def _at(pull: PullRequest, path: Path, timeline: Timeline | None, anchor: datetime) -> datetime:
    """When the pull request was opened: its own ``at``, else when its chunk last entered a land node."""
    if pull.at is not None:
        try:
            return instant(pull.at, anchor, (*path, "at"))
        except TimelineRefusal as exc:
            raise DeliveryRefusal(exc.path, str(exc)) from None
    if timeline is None:
        return anchor
    landed = [visit.entered for visit in timeline.visits if visit.node.action == LAND_ACTION]
    return landed[-1] if landed else timeline.minted


def _item(
    chunk_key: str,
    index: int,
    pull: PullRequest,
    full: str,
    base: str,
    at: datetime,
    places: Places,
    *,
    anchor: datetime,
    seed: int,
    prefix: str,
) -> ForgeItem:
    commits: list[dict[str, object]] = []
    for position, commit in enumerate(pull.commits):
        author = places.username(commit.author)
        if author is None:
            raise DeliveryRefusal(
                ("pull_requests", index, "commits", position, "author"), f"unresolved person reference {commit.author}"
            )
        try:
            stamp = instant(commit.at, anchor, ())
        except TimelineRefusal:
            raise DeliveryRefusal(
                ("pull_requests", index, "commits", position, "at"), f"invalid time {commit.at!r}"
            ) from None
        commits.append({"message": commit.message, "author": author, "at": stamp.isoformat(), "files": commit.files})
    if not commits:
        commits.append(
            {
                "message": DEFAULT_COMMIT_MESSAGE,
                "author": PULL_AUTHOR,
                "at": at.isoformat(),
                "files": {default_commit_path(chunk_key): f"{chunk_key}\n"},
            }
        )
    item: dict[str, object] = {
        "op": "pull",
        "key": pull_key(chunk_key, full),
        "repo": full,
        "branch": pull.branch,
        "base": base,
        "title": pull.title if pull.title is not None else pull.branch,
        "body": DEFAULT_BODY
        if pull.body is None
        else generate_text(pull.body, seed=seed, prefix=prefix, key=chunk_key, field=f"pull_requests.{index}.body"),
        "author": PULL_AUTHOR,
        "at": at.isoformat(),
        "state": pull.state,
        "commits": commits,
    }
    if pull.state == "open":
        # The forge's default is passed, which the land node would merge.
        item["checks"] = PENDING
    elif pull.checks is not None:
        item["checks"] = pull.checks
    return item


def duplicate_branches(chunks: Sequence[tuple[int, Chunk]]) -> Iterator[tuple[int, Path, str]]:
    """Each pull request whose repository and branch an earlier chunk of the apply already declares, with the position
    of its chunk in ``chunks``."""
    seen: dict[tuple[str, str], str] = {}
    for position, chunk in chunks:
        for index, pull in enumerate(chunk.pull_requests):
            owner = seen.setdefault((pull.repo, pull.branch), chunk.key)
            if owner != chunk.key:
                yield (
                    position,
                    ("pull_requests", index, "branch"),
                    f"branch {pull.branch} of {pull.repo} is already declared by chunk {owner}",
                )


def check_batches(pulls: Sequence[PlannedPull], cap: int = BATCH_ITEMS) -> list[list[PlannedPull]]:
    """The pull requests packed in order into seed requests of at most ``cap`` items, each marked with its batch."""
    packed = pack([(pull.item,) for pull in pulls], cap)
    batches: list[list[PlannedPull]] = []
    position = 0
    for number, batch in enumerate(packed):
        batches.append([replace(pull, batch=number) for pull in pulls[position : position + len(batch)]])
        position += len(batch)
    return batches


def answered(pull: PlannedPull, result: SeedResult) -> PlannedPull:
    """The pull request with the forge's answer for it: held, or not."""
    return replace(pull, held=None if result.created else result)


def pull_differences(chunk_key: str, pulls: Sequence[PlannedPull], held_chunk: bool) -> list[Difference]:
    """Each field a pull request the forge holds differs in, under the chunk.

    On a chunk the store holds, a declared pull request the forge lacks is a difference too: it is written only with
    its chunk."""
    found: list[Difference] = []
    for pull in pulls:
        name = f"pull_requests.{pull.index}"
        if pull.held is None:
            if held_chunk:
                found.append(Difference("chunk", chunk_key, name, None, pull.state))
            continue
        for key, value in sorted(pull.held.differs.items()):
            found.append(Difference("chunk", chunk_key, f"{name}.{key}", value, pull.item.get(key)))
    return found
