"""Backlog reference, expansion, and reconciliation rules over a read-only target snapshot.

A backlog's labels and issues go to the mock forge as seed items. An issue travels with every one of its comments, so
the forge writes or refuses the issue and its thread together; items are packed into requests of at most
:data:`BATCH_ITEMS`, and an issue whose own thread exceeds that travels alone.
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, cast

from .application import ApplicationPlan, ApplicationRefusal, Difference, Document, Intention
from .fillers.text import generate_text
from .fillers.thread import generate_thread
from .models import BacklogFixture, Fixture, Issue, ShellFixture
from .persistence import LedgerEntry
from .time import resolve_invitation_time

#: The most seed items one forge request carries.
BATCH_ITEMS = 100

#: The intention kinds a backlog writes to the mock forge.
FORGE_KINDS = frozenset({"label", "issue"})

ForgeItem = Mapping[str, object]
Group = tuple[ForgeItem, ...]


@dataclass(frozen=True)
class SeedResult:
    """The forge's answer for one label or issue: ``created`` when it holds no such key."""

    key: str
    created: bool
    number: int | None = None
    differs: Mapping[str, object] = field(default_factory=dict[str, object])


@dataclass(frozen=True)
class BacklogSnapshot:
    """What the env holds that a backlog's references and keys resolve against.

    ``repositories`` maps a repository slug to its forge ``owner/repo``, ``people`` a person key to its username, and
    ``ledger`` the forge's ``label`` and ``issue`` rows by ``(kind, key)``. ``absent_repositories`` names the forge
    repositories this apply creates before it writes the backlog, so nothing is checked against them.
    """

    repositories: Mapping[str, str]
    people: Mapping[str, str]
    ledger: Mapping[tuple[str, str], LedgerEntry]
    instant: datetime
    absent_repositories: frozenset[str] = frozenset()


class BacklogReader(Protocol):
    def snapshot(self, repositories: frozenset[str], people: frozenset[str]) -> BacklogSnapshot: ...

    def check(self, items: Sequence[ForgeItem]) -> Sequence[SeedResult]: ...


def shell_references(fixtures: Sequence[Fixture]) -> tuple[dict[str, str], dict[str, str]]:
    """The repository slugs (to ``owner/repo``) and person keys (to username) the shell fixtures declare."""
    repositories: dict[str, str] = {}
    people: dict[str, str] = {}
    for fixture in fixtures:
        if isinstance(fixture, ShellFixture):
            repositories.update({record.slug: f"{record.owner}/{record.repo}" for record in fixture.repositories})
            people.update({record.key: record.username for record in fixture.people})
    return repositories, people


def pack(groups: Sequence[Group], cap: int = BATCH_ITEMS) -> list[list[Group]]:
    """Pack groups in order into requests of at most ``cap`` items, never splitting a group."""
    batches: list[list[Group]] = []
    current: list[Group] = []
    size = 0
    for group in groups:
        if current and size + len(group) > cap:
            batches.append(current)
            current, size = [], 0
        current.append(group)
        size += len(group)
    if current:
        batches.append(current)
    return batches


def _fixtures(documents: Sequence[Document]) -> Iterator[tuple[Document, BacklogFixture]]:
    for document in documents:
        yield document, cast(BacklogFixture, document.fixture)


def _comment_authors(issue: Issue) -> list[tuple[tuple[str | int, ...], str]]:
    if isinstance(issue.comments, list):
        return [(("comments", index, "author"), comment.author) for index, comment in enumerate(issue.comments)]
    return [
        (("comments", "generate", "authors", index), key) for index, key in enumerate(issue.comments.generate.authors)
    ]


class _Resolver:
    """Resolves one document's references against the snapshot, refusing at the reference's line."""

    def __init__(self, snapshot: BacklogSnapshot) -> None:
        self.snapshot = snapshot

    def repository(self, document: Document, path: tuple[str | int, ...], slug: str) -> str:
        found = self.snapshot.repositories.get(slug)
        if found is None:
            raise ApplicationRefusal(f"{document.location(path)}: unresolved repository reference {slug}")
        return found

    def username(self, document: Document, path: tuple[str | int, ...], key: str) -> str:
        found = self.snapshot.people.get(key)
        if found is None:
            raise ApplicationRefusal(f"{document.location(path)}: unresolved person reference {key}")
        return found

    def at(self, document: Document, path: tuple[str | int, ...], value: str) -> datetime:
        try:
            return resolve_invitation_time(value, self.snapshot.instant)
        except ValueError:
            raise ApplicationRefusal(f"{document.location(path)}: invalid time {value!r}") from None


def expand_issue(
    document: Document, index: int, issue: Issue, resolver: _Resolver, prefix: str, *, seed: int = 1
) -> Group:
    """The issue's seed item followed by each of its comments, generated text and thread expanded."""
    base: tuple[str | int, ...] = ("issues", index)
    repo = resolver.repository(document, (*base, "repo"), issue.repo)
    at = resolver.at(document, (*base, "at"), issue.at)
    item: dict[str, object] = {
        "op": "issue",
        "key": issue.key,
        "repo": repo,
        "title": issue.title,
        "body": generate_text(issue.body, seed=seed, prefix=prefix, key=issue.key, field="body"),
        "labels": list(issue.labels),
        "author": resolver.username(document, (*base, "author"), issue.author),
        "at": at.isoformat(),
        "state": issue.state,
    }
    if "state_reason" in issue.model_fields_set:
        item["state_reason"] = issue.state_reason
    comments: list[ForgeItem] = []
    if isinstance(issue.comments, list):
        for position, comment in enumerate(issue.comments):
            path = (*base, "comments", position)
            comments.append(
                {
                    "op": "comment",
                    "issue_key": issue.key,
                    "author": resolver.username(document, (*path, "author"), comment.author),
                    "at": resolver.at(document, (*path, "at"), comment.at).isoformat(),
                    "body": generate_text(
                        comment.body, seed=seed, prefix=prefix, key=issue.key, field=f"comments.{position}.body"
                    ),
                }
            )
    else:
        spec = issue.comments.generate
        usernames = {
            key: resolver.username(document, (*base, "comments", "generate", "authors", position), key)
            for position, key in enumerate(spec.authors)
        }
        for comment in generate_thread(
            spec,
            issue_at=at,
            instant=resolver.snapshot.instant,
            seed=seed,
            prefix=prefix,
            key=issue.key,
            field="comments",
        ):
            comments.append(
                {
                    "op": "comment",
                    "issue_key": issue.key,
                    "author": usernames[comment.author],
                    "at": comment.at.isoformat(),
                    "body": comment.body,
                }
            )
    return (item, *comments)


def _group_key(group: Group) -> str:
    head = group[0]
    if head["op"] == "label":
        return f"{head['repo']}/{head['name']}"
    return str(head["key"])


class BacklogHandler:
    def __init__(self, reader: BacklogReader, *, cap: int = BATCH_ITEMS) -> None:
        self._reader = reader
        self._cap = cap

    def validate(self, documents: Sequence[Document]) -> None:
        labels: set[tuple[str, str]] = set()
        work: set[str] = set()
        for document, fixture in _fixtures(documents):
            for index, record in enumerate(fixture.labels):
                for position, name in enumerate(record.names):
                    if (record.repo, name) in labels:
                        raise ApplicationRefusal(
                            f"{document.location(('labels', index, 'names', position))}: "
                            f"duplicate label {name} for repository {record.repo}"
                        )
                    labels.add((record.repo, name))
            for index, issue in enumerate(fixture.issues):
                if issue.key in work:
                    raise ApplicationRefusal(f"{document.location(('issues', index))}: duplicate work key {issue.key}")
                work.add(issue.key)
            if fixture.hub_items:
                raise ApplicationRefusal(f"{document.location(('hub_items', 0))}: hub items are not yet applied")

    def plan(self, documents: Sequence[Document], prefix: str) -> ApplicationPlan:
        repositories: set[str] = set()
        people: set[str] = set()
        for _, fixture in _fixtures(documents):
            repositories.update(record.repo for record in fixture.labels)
            for issue in fixture.issues:
                repositories.add(issue.repo)
                people.add(issue.author)
                people.update(key for _, key in _comment_authors(issue))
        snapshot = self._reader.snapshot(frozenset(repositories), frozenset(people))
        resolver = _Resolver(snapshot)
        declared: set[str] = {
            entry.key for (kind, _), entry in snapshot.ledger.items() if kind == "label" and entry.state == "done"
        }
        label_groups: list[Group] = []
        for document, fixture in _fixtures(documents):
            for index, record in enumerate(fixture.labels):
                repo = resolver.repository(document, ("labels", index, "repo"), record.repo)
                for name in record.names:
                    declared.add(f"{repo}/{name}")
                    label_groups.append(({"op": "label", "repo": repo, "name": name},))
        issue_groups: list[Group] = []
        for document, fixture in _fixtures(documents):
            for index, issue in enumerate(fixture.issues):
                group = expand_issue(document, index, issue, resolver, prefix)
                repo = str(group[0]["repo"])
                for position, name in enumerate(issue.labels):
                    if f"{repo}/{name}" not in declared:
                        raise ApplicationRefusal(
                            f"{document.location(('issues', index, 'labels', position))}: "
                            f"label {name} is not declared for repository {issue.repo}"
                        )
                issue_groups.append(group)
        return self._reconcile(pack([*label_groups, *issue_groups], self._cap), snapshot)

    def _reconcile(self, batches: Sequence[Sequence[Group]], snapshot: BacklogSnapshot) -> ApplicationPlan:
        intentions: list[Intention] = []
        differences: list[Difference] = []
        for index, batch in enumerate(batches):
            checked = [group for group in batch if str(group[0]["repo"]) not in snapshot.absent_repositories]
            results: Sequence[SeedResult] = (
                self._reader.check([item for group in checked for item in group]) if checked else ()
            )
            answers = {_group_key(group): result for group, result in zip(checked, results, strict=True)}
            for group in batch:
                head = group[0]
                kind, key = str(head["op"]), _group_key(group)
                result = answers.get(key, SeedResult(key, True))
                if result.key != key:
                    raise ApplicationRefusal(f"forge answered {result.key} for {kind} {key}")
                if result.created:
                    intentions.append(Intention(kind, key, "create", context={"batch": index, "items": group}))
                    continue
                if result.differs:
                    intentions.append(Intention(kind, key, "unreconciled"))
                    for name, held in result.differs.items():
                        declared = len(group) - 1 if name == "comments" else head.get(name)
                        differences.append(Difference(kind, key, name, held, declared))
                    continue
                minted = key if kind == "label" else str(result.number)
                entry = snapshot.ledger.get((kind, key))
                recorded = entry is not None and entry.state == "done" and entry.minted_id == minted
                action = "unchanged" if recorded else "adopt"
                intentions.append(Intention(kind, key, action, context={"batch": index, "minted_id": minted}))
        return ApplicationPlan(tuple(intentions), tuple(differences))
