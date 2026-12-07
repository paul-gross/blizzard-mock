"""Backlog reference, expansion, and reconciliation rules over a read-only target snapshot.

A backlog's labels and issues go to the mock forge as seed items. An issue travels with every one of its comments, so
the forge writes or refuses the issue and its thread together; items are packed into requests of at most
:data:`BATCH_ITEMS`, and an issue whose own thread exceeds that travels alone.
"""

from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, cast

from .application import ApplicationPlan, ApplicationRefusal, Difference, Document, Intention
from .fillers.text import generate_text
from .fillers.thread import generate_thread
from .models import BacklogFixture, Fixture, HubItem, Issue, ShellFixture
from .persistence import LedgerEntry
from .time import resolve_fixture_instant

#: The most seed items one forge request carries.
BATCH_ITEMS = 100

#: The intention kinds a backlog writes to the mock forge.
FORGE_KINDS = frozenset({"label", "issue"})

ForgeItem = Mapping[str, object]
Group = tuple[ForgeItem, ...]


@dataclass(frozen=True)
class SeedResult:
    """The forge's answer for one label, issue or pull request: ``created`` when it holds no such key. A pull request
    carries its branch's ``head_sha`` and, once merged, the ``merge_commit_sha`` its merge put on the base."""

    key: str
    created: bool
    number: int | None = None
    differs: Mapping[str, object] = field(default_factory=dict[str, object])
    head_sha: str | None = None
    merge_commit_sha: str | None = None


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


@dataclass(frozen=True)
class HubWorkItem:
    """A work item of the tenant's ``hub`` source, with the chunk ``chunk_work_refs`` gives it and that chunk's
    urgency."""

    ref: str
    project_id: str
    title: str
    body: str
    stated_priority: str | None
    chunk_id: str | None
    urgency_id: str | None


@dataclass(frozen=True)
class HubItemSnapshot:
    """What the tenant holds that a backlog's hub items resolve and recover against.

    ``projects`` and ``urgencies`` map each slug the apply or the env holds to its id, ``None`` for one this apply
    creates. ``ledger`` holds the tenant's ``hub_item`` rows by key, and ``items`` the ``hub`` source's work items, read
    only when a row needs them.
    """

    projects: Mapping[str, str | None]
    urgencies: Mapping[str, str | None]
    ledger: Mapping[str, LedgerEntry]
    items: Sequence[HubWorkItem] = ()


class BacklogReader(Protocol):
    def snapshot(self, repositories: frozenset[str], people: frozenset[str]) -> BacklogSnapshot: ...

    def check(self, items: Sequence[ForgeItem]) -> Sequence[SeedResult]: ...

    def hub_items(self, keys: frozenset[str]) -> HubItemSnapshot: ...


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
            return resolve_fixture_instant(value, self.snapshot.instant)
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


def issue_ledger_id(repo: str, number: object) -> str:
    """An issue's ledger id, ``<owner>/<repo>#<number>``: the forge's numbers are per repository."""
    return f"{repo}#{number}"


def _group_key(group: Group) -> str:
    head = group[0]
    if head["op"] == "label":
        return f"{head['repo']}/{head['name']}"
    return str(head["key"])


def recovery_candidates(
    record: HubItem, entry: LedgerEntry, snapshot: HubItemSnapshot, held: Collection[str]
) -> list[HubWorkItem]:
    """The work items a pending hub item's interrupted POST may have minted.

    Each is in the item's project, at or past the counter read before the POST, with the item's title and body, and
    holds a chunk no ledger row records. Title and body alone do not identify an item: every copy of a backlog shares
    them.
    """
    project = snapshot.projects.get(record.project)
    after = entry.after_ref if entry.after_ref is not None else 1
    return [
        item
        for item in snapshot.items
        if project is not None
        and item.project_id == project
        and item.ref.isdigit()
        and int(item.ref) >= after
        and item.title == record.title
        and item.body == record.body
        and item.chunk_id is not None
        and item.chunk_id not in held
    ]


def _hub_item_differences(
    key: str, declared: Mapping[str, object], project: str, item: HubWorkItem, snapshot: HubItemSnapshot
) -> list[Difference]:
    """Each declared field the held work item, or the chunk it minted, holds otherwise; slugs shown for ids."""
    differences = [
        Difference("hub_item", key, name, held, declared[name])
        for name, held in (("title", item.title), ("body", item.body), ("stated_priority", item.stated_priority))
        if name in declared and held != declared[name]
    ]
    if snapshot.projects.get(project) != item.project_id:
        slugs = {identity: slug for slug, identity in snapshot.projects.items() if identity is not None}
        differences.append(Difference("hub_item", key, "project", slugs.get(item.project_id, item.project_id), project))
    urgency = declared.get("urgency")
    if isinstance(urgency, str) and snapshot.urgencies.get(urgency) != item.urgency_id:
        slugs = {identity: slug for slug, identity in snapshot.urgencies.items() if identity is not None}
        held = slugs.get(item.urgency_id, item.urgency_id) if item.urgency_id is not None else None
        differences.append(Difference("hub_item", key, "urgency", held, urgency))
    return differences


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
            for section, records in (("issues", fixture.issues), ("hub_items", fixture.hub_items)):
                for index, record in enumerate(records):
                    if record.key in work:
                        raise ApplicationRefusal(
                            f"{document.location((section, index))}: duplicate work key {record.key}"
                        )
                    work.add(record.key)

    def plan(self, documents: Sequence[Document], prefix: str, declarations: object = None) -> ApplicationPlan:
        forge = self._plan_forge(documents, prefix)
        hub = self._plan_hub_items(documents)
        return ApplicationPlan((*forge.intentions, *hub.intentions), (*forge.differences, *hub.differences))

    def _plan_hub_items(self, documents: Sequence[Document]) -> ApplicationPlan:
        keys = frozenset(item.key for _, fixture in _fixtures(documents) for item in fixture.hub_items)
        if not keys:
            return ApplicationPlan((), ())
        snapshot = self._reader.hub_items(keys)
        chunks = {item.chunk_id: item for item in snapshot.items if item.chunk_id is not None}
        held = {entry.minted_id for entry in snapshot.ledger.values() if entry.minted_id is not None}
        intentions: list[Intention] = []
        differences: list[Difference] = []
        for document, fixture in _fixtures(documents):
            for index, record in enumerate(fixture.hub_items):
                base: tuple[str | int, ...] = ("hub_items", index)
                if record.project not in snapshot.projects:
                    raise ApplicationRefusal(
                        f"{document.location((*base, 'project'))}: unresolved project reference {record.project}"
                    )
                if record.urgency is not None and record.urgency not in snapshot.urgencies:
                    raise ApplicationRefusal(
                        f"{document.location((*base, 'urgency'))}: unresolved urgency reference {record.urgency}"
                    )
                value: dict[str, object] = {"title": record.title, "body": record.body}
                if record.stated_priority is not None:
                    value["stated_priority"] = record.stated_priority
                if record.urgency is not None:
                    value["urgency"] = record.urgency
                create = Intention("hub_item", record.key, "create", value, {"project": record.project})
                entry = snapshot.ledger.get(record.key)
                if entry is None:
                    intentions.append(create)
                elif entry.state == "pending":
                    found = recovery_candidates(record, entry, snapshot, held)
                    if len(found) > 1:
                        raise ApplicationRefusal(
                            f"{document.location(base)}: hub item {record.key} has {len(found)} recovery candidates: "
                            f"refs {', '.join(item.ref for item in found)}"
                        )
                    if found:
                        chunk = cast(str, found[0].chunk_id)
                        held.add(chunk)
                        intentions.append(Intention("hub_item", record.key, "adopt", context={"minted_id": chunk}))
                    else:
                        intentions.append(create)
                else:
                    item = chunks.get(entry.minted_id) if entry.minted_id is not None else None
                    if item is None:
                        intentions.append(create)
                        continue
                    found_differences = _hub_item_differences(record.key, value, record.project, item, snapshot)
                    differences.extend(found_differences)
                    intentions.append(
                        Intention("hub_item", record.key, "unreconciled" if found_differences else "unchanged")
                    )
        return ApplicationPlan(tuple(intentions), tuple(differences))

    def _plan_forge(self, documents: Sequence[Document], prefix: str) -> ApplicationPlan:
        if not any(fixture.labels or fixture.issues for _, fixture in _fixtures(documents)):
            return ApplicationPlan((), ())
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
                minted = key if kind == "label" else issue_ledger_id(str(head["repo"]), result.number)
                entry = snapshot.ledger.get((kind, key))
                recorded = entry is not None and entry.state == "done" and entry.minted_id == minted
                action = "unchanged" if recorded else "adopt"
                intentions.append(Intention(kind, key, action, context={"batch": index, "minted_id": minted}))
        return ApplicationPlan(tuple(intentions), tuple(differences))
