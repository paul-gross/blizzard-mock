"""The activity kind's chunks and events: reference resolution, the step-3 refusals, and the plan to create each one.

A refusal names the fixture file and line of the field at fault and is made before any write. A field the kind does
not apply is refused in :meth:`ActivityHandler.validate`, before any hub request.
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import cast

from ..application import ApplicationPlan, ApplicationRefusal, DeclarationView, Difference, Document, Intention
from ..backlog import issue_ledger_id
from ..enums import LandingPolicy
from ..fillers.text import generate_text
from ..fillers.transcript import generate_transcript
from ..graph_structure import GraphStructure, structure_of_definition
from ..models import (
    ActivityFixture,
    Chunk,
    Forge,
    GraphDefinition,
    Host,
    HubItem,
    Issue,
    NeedsHuman,
    Paused,
    Person,
    Project,
    Ready,
    Repository,
    Runner,
    Running,
    Settings,
    Stopped,
    WaitingOnHuman,
    WorkSource,
)
from . import delivery
from .compare import Declared, differences
from .delivery import DeliveryRefusal, PlannedPull
from .held import HeldChunk, derive_status
from .rows import environments_of, records_runner
from .self_runner import (
    SELF,
    HeldMirror,
    MirrorPlan,
    OpenQuestion,
    SelfRunner,
    SelfRunnerUnavailable,
    imposed_by,
    mirror_differences,
    mirrored_visit,
    names_self,
    resolve_self,
    sample_rows,
    self_only_fields,
    session_content,
    session_id_of,
    session_lost,
)
from .snapshot import (
    DEFAULT_GRAPH,
    DEFAULT_PROJECT,
    HUB_SOURCE,
    ActivityReader,
    ActivitySnapshot,
    HeldRunner,
    References,
)
from .timeline import (
    HUB,
    Timeline,
    TimelineRefusal,
    build_timeline,
    claimed_shape,
    delivery_instants,
    instant,
    questions_of,
    status_facts,
    visited_nodes,
)
from .usage_events import HeldEvent, PlannedEvent, PlannedUsage, UsageRefusal
from .usage_events import events as event_rules
from .usage_events import usage as usage_rules

#: The statuses whose issues no live chunk holds any longer.
FINISHED = ("done", "stopped")
#: The landing policy a repository that names none lands by, as the hub defaults it.
_DEFAULT_LANDING: LandingPolicy = "merge-on-checks"

Path = tuple[str | int, ...]


@dataclass(frozen=True)
class WorkRef:
    """One work item a chunk names: an ``issue`` or a ``hub_item``, with the slug of the work source holding it."""

    kind: str
    key: str
    source: str
    #: The forge repository, ``owner/repo``, of an issue.
    repo: str | None = None
    #: The ledger id an earlier apply wrote for the issue.
    held: str | None = None
    #: The state a declared issue is written in.
    state: str | None = None


@dataclass(frozen=True)
class _Entry:
    document: Document
    index: int
    chunk: Chunk
    defaults_graph: str | None
    defaults_project: str | None
    defaults_urgency: str | None

    def where(self, *path: str | int) -> str:
        return self.document.location(("chunks", self.index, *path))

    def refuse(self, path: Path, message: str) -> ApplicationRefusal:
        return ApplicationRefusal(f"{self.where(*path)}: {message}")


def _entries(documents: Sequence[Document]) -> Iterator[_Entry]:
    for document in documents:
        fixture = cast(ActivityFixture, document.fixture)
        defaults = fixture.defaults
        for index, chunk in enumerate(fixture.chunks):
            yield _Entry(
                document,
                index,
                chunk,
                defaults.graph if defaults else None,
                defaults.project if defaults else None,
                defaults.urgency if defaults else None,
            )


class _World:
    """The apply's declarations over the env's snapshot: what a slug or key resolves to, declared first."""

    def __init__(self, snapshot: ActivitySnapshot, declarations: DeclarationView, prefix: str) -> None:
        self.snapshot = snapshot
        self.records = declarations.records
        settings = self.declared("settings", "default_graph")
        #: The graph the hub mints a hub item's chunk on once this apply's settings are written; a prefixed apply
        #: writes none.
        self.default_graph = (
            settings.default_graph or DEFAULT_GRAPH
            if isinstance(settings, Settings) and not prefix
            else snapshot.default_graph
        )
        self.self_runner: SelfRunner | None = None
        self.self_refusal = "the env has no runner for self to name"
        if snapshot.self_facts is not None:
            try:
                self.self_runner = resolve_self(snapshot.self_facts)
            except SelfRunnerUnavailable as exc:
                self.self_refusal = str(exc)

    def declared(self, kind: str, key: str) -> object | None:
        return self.records.get((kind, None, key))

    def names_hub_item(self, key: str) -> bool:
        """Whether the work reference ``key`` names a hub item rather than an issue."""
        if isinstance(self.declared("hub_item", key), HubItem):
            return True
        return self.declared("issue", key) is None and key in self.snapshot.hub_items

    def project_sources(self, slug: str) -> frozenset[str] | None:
        project = self.declared("project", slug)
        if isinstance(project, Project):
            return frozenset(project.sources)
        held = self.snapshot.projects.get(slug)
        if held is None and slug == DEFAULT_PROJECT and not self.snapshot.known:
            return frozenset()
        return held

    def locator(self, source: str) -> str | None:
        declared = self.declared("source", source)
        return declared.locator if isinstance(declared, WorkSource) else self.snapshot.sources.get(source)

    def repository(self, slug: str) -> str | None:
        declared = self.declared("repository", slug)
        if isinstance(declared, Repository):
            return f"{declared.owner}/{declared.repo}"
        return self.snapshot.repositories.get(slug)

    def base_branch(self, project: str, slug: str) -> str | None:
        declared = self.declared("project", project)
        overrides = declared.repository_branches if isinstance(declared, Project) else None
        if overrides is None:
            overrides = self.snapshot.repository_branches.get(project, {})
        if slug in overrides:
            return overrides[slug]
        repository = self.declared("repository", slug)
        return repository.base_branch if isinstance(repository, Repository) else self.snapshot.base_branches.get(slug)

    def landing_policy(self, slug: str) -> str:
        declared = self.declared("repository", slug)
        if isinstance(declared, Repository) and declared.landing_policy is not None:
            return declared.landing_policy
        return self.snapshot.landing_policies.get(slug, _DEFAULT_LANDING)

    def linked_repositories(self, project: str) -> frozenset[str] | None:
        declared = self.declared("project", project)
        if isinstance(declared, Project) and "repositories" in declared.model_fields_set:
            return frozenset(declared.repositories)
        if project in self.snapshot.projects:
            return self.snapshot.project_repositories.get(project, frozenset())
        if isinstance(declared, Project) or (project == DEFAULT_PROJECT and not self.snapshot.known):
            return frozenset()
        return None

    def api_base(self, slug: str) -> str | None:
        declared = self.declared("repository", slug)
        forge = declared.forge if isinstance(declared, Repository) else self.snapshot.repository_forges.get(slug)
        if forge is None:
            return None
        record = self.declared("forge", forge)
        return record.api_base if isinstance(record, Forge) else self.snapshot.forge_bases.get(forge)

    def urgency_known(self, slug: str) -> bool:
        return self.declared("urgency", slug) is not None or slug in self.snapshot.urgencies or not self.snapshot.known

    def runner(self, key: str) -> HeldRunner | None:
        if key == SELF:
            found = self.self_runner
            return None if found is None else HeldRunner(found.projects, found.gates)
        declared = self.declared("runner", key)
        if isinstance(declared, Runner):
            served = [item.project for item in declared.bindings] if declared.host is not None else declared.projects
            return HeldRunner(frozenset(served), frozenset(declared.gates))
        return self.snapshot.runners.get(key)

    def workspace(self, key: str, project: str) -> str:
        """The workspace runner ``key`` binds to ``project``, else its key, which a runner registers as its own."""
        declared = self.declared("runner", key)
        bound: Mapping[str, str]
        if isinstance(declared, Runner):
            bound = {item.project: item.workspace for item in declared.bindings}
        else:
            held = self.snapshot.runners.get(key)
            bound = {} if held is None else held.workspaces
        return bound.get(project, key)

    def claim_limit(self, key: str, project: str) -> int:
        """The environments one claim by runner ``key`` may hold: one unless a connected host says otherwise."""
        declared = self.declared("runner", key)
        limits: Mapping[str, int] = {}
        if not isinstance(declared, Runner):
            held = self.snapshot.runners.get(key)
            limits = {} if held is None else held.claim_limits
        elif declared.host is not None:
            host = self.declared("host", declared.host)
            if not isinstance(host, Host):
                limits = self.snapshot.hosts.get(declared.host, {})
            elif host.presence != "never-connected":
                limits = {item.workspace_id: item.claim_limit for item in host.workspaces}
        return limits.get(self.workspace(key, project), 1)

    def username(self, key: str) -> str | None:
        declared = self.declared("person", key)
        return declared.username if isinstance(declared, Person) else self.snapshot.people.get(key)

    def structure(self, name: str) -> GraphStructure | None:
        declared = self.declared("graph", name)
        held = self.snapshot.graphs.get(name)
        if held is not None:
            return held
        if isinstance(declared, GraphDefinition):
            return structure_of_definition(declared.definition)
        return None

    def graph_known(self, name: str) -> bool:
        return self.declared("graph", name) is not None or name in self.snapshot.graphs or not self.snapshot.known


def _validate_chunk(entry: _Entry) -> None:
    chunk = entry.chunk
    if chunk.runner != SELF:
        for field in self_only_fields(chunk):
            raise entry.refuse((field,), f"{field} is accepted only on a chunk run by self")
    for field, names in (("work", chunk.work), ("after", chunk.after)):
        for index, name in enumerate(names):
            if name in names[:index]:
                raise entry.refuse((field, index), f"{field} names {name} more than once")
    if isinstance(chunk, WaitingOnHuman) and chunk.questions and all(item.answer for item in chunk.questions):
        raise entry.refuse(("questions",), "every question is answered, so the hub derives no waiting_on_human")
    if isinstance(chunk, Running):
        for position, question in enumerate(chunk.questions):
            if question.answer is None:
                raise entry.refuse(("questions", position), "an open question makes the hub derive waiting_on_human")
    environments = environments_of(chunk)
    for index, name in enumerate(environments):
        if name in environments[:index]:
            raise entry.refuse(("environments", index), f"environments names {name} more than once")
    if environments and chunk.runner is None:
        raise entry.refuse(("environments",), "a chunk with no runner holds no route for its environments")
    if environments and chunk.runner == SELF:
        raise entry.refuse(
            ("environments",), "runner self binds one environment per chunk, so its route holds no others"
        )
    visited = set(visited_nodes(chunk))
    for index, artifact in enumerate(chunk.artifacts):
        if artifact.node not in visited:
            raise entry.refuse(
                ("artifacts", index, "node"),
                f"artifact {artifact.name} is at node {artifact.node}, which the chunk never visits",
            )
        if artifact.kind == "asset" and artifact.content is None:
            raise entry.refuse(("artifacts", index, "content"), f"asset artifact {artifact.name} has no content")
    for index, name in enumerate(chunk.after):
        if name == chunk.key:
            raise entry.refuse(("after", index), "a chunk cannot come after itself")
    for path, message in delivery.static_refusals(chunk):
        raise entry.refuse(path, message)
    for path, message in usage_rules.static_refusals(chunk, _NOMINAL):
        raise entry.refuse(path, message)


def _check_cycles(entries: Sequence[_Entry]) -> None:
    after = {entry.chunk.key: entry for entry in entries}
    state: dict[str, int] = {}

    def visit(key: str, trail: list[str]) -> None:
        if state.get(key) == 2:
            return
        if state.get(key) == 1:
            entry = after[key]
            raise entry.refuse(("after",), f"after cycle: {' -> '.join([*trail[trail.index(key) :], key])}")
        state[key] = 1
        for prerequisite in after[key].chunk.after:
            if prerequisite in after:
                visit(prerequisite, [*trail, key])
        state[key] = 2

    for key in after:
        visit(key, [])


class ActivityHandler:
    """Plans an activity fixture's chunks: each is created, or already held. A chunk run by ``self`` also owes the
    env's runner its mirror."""

    def __init__(self, reader: ActivityReader, seed: int = 1) -> None:
        self._reader = reader
        self._seed = seed

    def validate(self, documents: Sequence[Document]) -> None:
        entries = list(_entries(documents))
        seen: set[str] = set()
        for entry in entries:
            if entry.chunk.key in seen:
                raise entry.refuse((), f"duplicate chunk key {entry.chunk.key}")
            seen.add(entry.chunk.key)
            _validate_chunk(entry)
            try:
                for _ in status_facts(entry.chunk, _NOMINAL):
                    pass
                for index, step in enumerate(entry.chunk.history):
                    _check_time(step.at, ("history", index, "at"))
                if entry.chunk.minted is not None:
                    _check_time(entry.chunk.minted, ("minted",))
                delivery_instants(entry.chunk, _NOMINAL)
            except TimelineRefusal as exc:
                raise entry.refuse(exc.path, str(exc)) from None
        for position, path, message in delivery.duplicate_branches(list(enumerate(entry.chunk for entry in entries))):
            raise entries[position].refuse(path, message)
        _check_cycles(entries)
        # A prefix is the same on every key, so it neither makes nor breaks a duplicate.
        for where, message in event_rules.static_refusals(documents, "", _NOMINAL):
            raise ApplicationRefusal(f"{where}: {message}")

    def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
        entries = list(_entries(documents))
        keys = [key for _, _, key in event_rules.declared_keys(documents, prefix)]
        if not entries and not keys:
            return ApplicationPlan((), ())
        graphs = frozenset(entry.chunk.graph or entry.defaults_graph or DEFAULT_GRAPH for entry in entries)
        references = _references(entries, documents, frozenset(keys))
        references = replace(references, hosts=_undeclared_hosts(references.runners, declarations))
        world = _World(self._reader.snapshot(graphs, references), declarations, prefix)
        minted_on = frozenset(_graph_of(entry, world) for entry in entries)
        if not minted_on <= graphs:
            # Only the first read tells the tenant's default graph and its hub items: read again, naming their graph.
            world = _World(self._reader.snapshot(minted_on, references), declarations, prefix)
        snapshot = world.snapshot
        resolved = [self._resolve(entry, world, prefix) for entry in entries]
        _check_environments(resolved)
        self._check_work(resolved, world)
        resolved = self._check_pulls(resolved, world)
        # A held chunk no apply recorded reads back by its id, so it is renamed to the key declaring it.
        names = {chunk_id: item.entry.chunk.key for item in resolved if (chunk_id := _held_id(item, snapshot))}
        held = {
            chunk_id: replace(state, after=frozenset(names.get(other, other) for other in state.after))
            for chunk_id, state in self._held(resolved, world).items()
        }
        mirrors = self._mirrors(resolved, snapshot)
        events = event_rules.expand(documents, snapshot.instant, seed=self._seed, prefix=prefix)
        # Every ``self`` is refused at its line first: the store check of an env with no runner can name none.
        for event in events:
            self._check_event(event, world)
        if any(names_self(item.entry.chunk) for item in resolved) or _events_name_self(documents):
            self._check_runner_store(snapshot)
        intentions: list[Intention] = []
        unreconciled: list[Difference] = []
        for item in resolved:
            intention, found = self._intention(item, world, held, mirrors)
            intentions.append(intention)
            unreconciled.extend(found)
        _hold_dependents(resolved, intentions, unreconciled)
        unwritten = frozenset(item.key for item in intentions if item.context.get("unwritten"))
        for intention, found in self._events(events, world, unwritten, names):
            intentions.append(intention)
            unreconciled.extend(found)
        return ApplicationPlan(tuple(intentions), tuple(unreconciled))

    def _events(
        self,
        planned: Sequence[PlannedEvent],
        world: _World,
        unwritten: frozenset[str],
        names: Mapping[str, str],
    ) -> list[tuple[Intention, list[Difference]]]:
        """Each event: created, adopted from a pending ledger row the store holds, else compared with its held row. One
        naming a chunk left unwritten is left unwritten too."""
        snapshot = world.snapshot
        ids = {
            ledger.minted_id
            for event in planned
            if (ledger := snapshot.events.get(event.key)) is not None and ledger.minted_id is not None
        }
        self_id = None if world.self_runner is None else world.self_runner.runner_id
        held: Mapping[str, HeldEvent] = self._reader.events(ids, self_id) if ids else {}
        result: list[tuple[Intention, list[Difference]]] = []
        for event in planned:
            ledger = snapshot.events.get(event.key)
            found = held.get(ledger.minted_id) if ledger is not None and ledger.minted_id is not None else None
            context: dict[str, object] = {"record": event}
            if event.runner == SELF:
                context["self"] = world.self_runner
            if ledger is not None and found is not None:
                context["id"] = ledger.minted_id
                if ledger.state == "pending":
                    result.append((Intention("event", event.key, "adopt", context=context), []))
                    continue
                if found.chunk is not None:
                    found = replace(found, chunk=names.get(found.chunk, found.chunk))
                differing = event_rules.event_differences(event, found)
                action = "unreconciled" if differing else "unchanged"
                result.append((Intention("event", event.key, action, context=context), differing))
                continue
            if event.chunk is not None and event.chunk in unwritten:
                difference = Difference("event", event.key, "chunk", None, event.chunk)
                result.append((Intention("event", event.key, "unreconciled", context=context), [difference]))
                continue
            context["id"] = ledger.minted_id if ledger is not None and ledger.state == "pending" else None
            result.append((Intention("event", event.key, "create", context=context), []))
        return result

    @staticmethod
    def _check_event(event: PlannedEvent, world: _World) -> None:
        snapshot = world.snapshot
        chunk, runner = event.chunk, event.runner
        if chunk is not None and world.declared("chunk", chunk) is None:
            ledger = snapshot.chunks.get(chunk)
            if ledger is None:
                raise ApplicationRefusal(f"{event.where('chunk')}: unresolved chunk reference {chunk}")
            if ledger.minted_id not in snapshot.held:
                lost = f"chunk {chunk} is recorded as {ledger.minted_id} but the store lost it"
                raise ApplicationRefusal(f"{event.where('chunk')}: {lost}")
        if runner == SELF:
            if not snapshot.known:
                raise ApplicationRefusal(
                    f"{event.where('runner')}: a tenant this apply would create holds no runner for self to name"
                )
            if world.self_runner is None:
                raise ApplicationRefusal(f"{event.where('runner')}: {world.self_refusal}")
        if runner is not None and world.runner(runner) is None and snapshot.known:
            raise ApplicationRefusal(f"{event.where('runner')}: unresolved runner reference {runner}")

    def _check_pulls(self, resolved: Sequence["_Resolved"], world: _World) -> list["_Resolved"]:
        """Ask the forge for every declared pull request, a batch per request; one in a repository the apply is about to
        create is not asked for, since the forge holds nothing there yet."""
        pulls = [pull for item in resolved for pull in item.pulls]
        if not pulls:
            return list(resolved)
        declared = {pull.repo for pull in pulls if isinstance(world.declared("repository", pull.slug), Repository)}
        absent = self._reader.absent_repositories(declared) if declared else frozenset[str]()
        answers: dict[str, PlannedPull] = {}
        for batch in delivery.check_batches(pulls):
            checked = [pull for pull in batch if pull.repo not in absent]
            results = self._reader.check_pulls([pull.item for pull in checked]) if checked else ()
            for pull, result in zip(checked, results, strict=True):
                if result.key != pull.key:
                    raise ApplicationRefusal(f"forge answered {result.key} for pull request {pull.key}")
                answers[pull.key] = delivery.answered(pull, result)
            for pull in batch:
                answers.setdefault(pull.key, pull)
        return [replace(item, pulls=tuple(answers[pull.key] for pull in item.pulls)) for item in resolved]

    def _held(self, resolved: Sequence["_Resolved"], world: _World) -> Mapping[str, HeldChunk]:
        """What the store holds of each declared chunk the env already has: its ledger row's chunk, or the chunk the
        hub minted for the hub item it names."""
        ids = {chunk_id for item in resolved if (chunk_id := _held_id(item, world.snapshot)) is not None}
        self_id = None if world.self_runner is None else world.self_runner.runner_id
        return self._reader.held(ids, self_id) if ids else {}

    def _mirrors(self, resolved: Sequence["_Resolved"], snapshot: ActivitySnapshot) -> Mapping[str, HeldMirror]:
        """What the runner store holds of each declared chunk its ledger says was mirrored, by lease id."""
        leases = {
            str(entry.minted_id): session_id_of(chunk_id)
            for item in resolved
            if (entry := snapshot.mirrors.get(item.entry.chunk.key)) is not None
            and entry.minted_id is not None
            and (chunk_id := _held_id(item, snapshot)) is not None
        }
        if not leases:
            return {}
        return self._reader.mirrors(leases)

    def _check_runner_store(self, snapshot: ActivitySnapshot) -> None:
        """Refuse, before any write, a runner store whose shape would not take a mirror."""
        self._reader.validate_runner_rows(sample_rows(snapshot.instant))

    def _check_self(self, entry: _Entry, world: _World, project: str) -> None:
        chunk = entry.chunk
        for path, key in ((("runner",), chunk.runner), (("decision", "imposed_by"), imposed_by(chunk))):
            if key != SELF:
                continue
            if not world.snapshot.known:
                raise entry.refuse(path, "a tenant this apply would create holds no runner for self to name")
            if world.self_runner is None:
                raise entry.refuse(path, world.self_refusal)
        runner = world.self_runner
        if chunk.runner != SELF:
            return
        if project not in runner.projects:
            raise entry.refuse(("runner",), f"runner self does not serve project {project}")
        if project not in runner.workspaces:
            raise entry.refuse(("runner",), f"the env's runner binds no workspace for project {project}")
        if chunk.transcript is not None and runner.transcripts_refusal is not None:
            raise entry.refuse(("transcript",), runner.transcripts_refusal)

    def _resolve(self, entry: _Entry, world: _World, prefix: str) -> "_Resolved":
        chunk, snapshot = entry.chunk, world.snapshot
        project = chunk.project or entry.defaults_project or DEFAULT_PROJECT
        sources = world.project_sources(project)
        if sources is None:
            raise entry.refuse(("project",) if chunk.project else (), f"unresolved project reference {project}")
        urgency = chunk.urgency or entry.defaults_urgency or snapshot.default_urgency
        if not world.urgency_known(urgency):
            raise entry.refuse(("urgency",) if chunk.urgency else (), f"unresolved urgency reference {urgency}")
        graph = _graph_of(entry, world)
        if not world.graph_known(graph):
            raise entry.refuse(("graph",) if chunk.graph else (), f"unresolved graph reference {graph}")
        self._check_self(entry, world, project)
        if chunk.runner is not None:
            held = world.runner(chunk.runner)
            if held is None and snapshot.known:
                raise entry.refuse(("runner",), f"unresolved runner reference {chunk.runner}")
            if held is not None and project not in held.projects:
                raise entry.refuse(("runner",), f"runner {chunk.runner} does not serve project {project}")
        for index, name in enumerate(chunk.repositories):
            if world.repository(name) is None:
                raise entry.refuse(("repositories", index), f"unresolved repository reference {name}")
        work = self._work(entry, world, sources)
        if chunk.runner is not None and world.runner(chunk.runner) is not None:
            limit = world.claim_limit(chunk.runner, project)
            if len(environments_of(chunk)) > limit:
                raise entry.refuse(
                    ("environments",), f"runner {chunk.runner} takes at most {limit} environments in one claim"
                )
        if environments_of(chunk) and any(ref.kind == "hub_item" for ref in work):
            raise entry.refuse(
                ("environments",), "the hub already minted this hub item's chunk, so its environments cannot be set"
            )
        for index, name in enumerate(chunk.after):
            if world.declared("chunk", name) is None and name not in snapshot.chunks:
                raise entry.refuse(("after", index), f"unresolved chunk reference {name}")
        usernames = self._people(entry, world)
        anchor = snapshot.instant
        ledger = snapshot.chunks.get(chunk.key)
        if ledger is not None and ledger.state == "pending":
            anchor = datetime.fromisoformat(ledger.created_at)
        structure = world.structure(graph)
        timeline: Timeline | None = None
        if structure is not None:
            timeline = self._timeline(entry, world, structure, anchor, graph, project)
        try:
            usage = usage_rules.expand(chunk, timeline, anchor, seed=self._seed, prefix=prefix)
        except UsageRefusal as exc:
            raise entry.refuse(exc.path, str(exc)) from None
        work_repos = [ref.repo for ref in work if ref.repo is not None]
        try:
            pulls = delivery.expand(
                chunk, project, world, work_repos, timeline, anchor=anchor, seed=self._seed, prefix=prefix
            )
        except DeliveryRefusal as exc:
            raise entry.refuse(exc.path, str(exc)) from None
        contents = {
            index: generate_text(
                cast(str, artifact.content),
                seed=self._seed,
                prefix=prefix,
                key=chunk.key,
                field=f"artifacts.{index}.content",
            )
            for index, artifact in enumerate(chunk.artifacts)
            if artifact.content is not None
        }
        mirrored = chunk.runner == SELF and timeline is not None and mirrored_visit(timeline) is not None
        if chunk.runner == SELF and timeline is not None and not mirrored:
            for field in self_only_fields(chunk):
                raise entry.refuse(
                    (field,), f"the chunk holds no visit at a runner node, so no lease carries its {field}"
                )
        current = None if timeline is None else timeline.current
        held_open = isinstance(chunk, WaitingOnHuman | NeedsHuman | Paused)
        if chunk.runner == SELF and held_open and current is not None and current.owner == HUB:
            raise entry.refuse(
                ("node",),
                f"a {chunk.status} chunk at hub node {current.node.name} has left its runner lease, so runner self "
                "cannot serve it",
            )
        transcript = (
            None
            if chunk.transcript is None
            else generate_transcript(
                chunk.transcript, seed=self._seed, prefix=prefix, key=chunk.key, field="transcript"
            )
        )
        mirror = None
        if mirrored and world.self_runner is not None:
            mirror = MirrorPlan(chunk, graph, project, world.self_runner, transcript)
        self_runner = world.self_runner if names_self(chunk) else None
        return _Resolved(
            entry,
            project,
            urgency,
            graph,
            work,
            usernames,
            contents,
            anchor,
            timeline,
            tuple(pulls),
            mirror,
            self_runner,
            tuple(usage),
            world.workspace(chunk.runner, project) if environments_of(chunk) and chunk.runner is not None else None,
        )

    def _timeline(
        self, entry: _Entry, world: _World, structure: GraphStructure, anchor: datetime, graph: str, project: str
    ) -> Timeline:
        chunk = entry.chunk
        shape = claimed_shape(chunk, structure)
        if isinstance(chunk, NeedsHuman) and chunk.runner is None:
            raise entry.refuse(("runner",), "a needs_human chunk needs a runner")
        try:
            timeline = build_timeline(shape, structure, anchor, None)
            facts = status_facts(chunk, anchor)
        except TimelineRefusal as exc:
            raise entry.refuse(exc.path, str(exc)) from None
        current = timeline.current
        visited = {visit.node.name for visit in timeline.visits}
        for index, artifact in enumerate(chunk.artifacts):
            if artifact.node not in visited:
                raise entry.refuse(
                    ("artifacts", index, "node"),
                    f"artifact {artifact.name} is at node {artifact.node}, where a chunk no runner claimed holds no "
                    "visit to record it",
                )
        if chunk.runner is not None and not records_runner(chunk, timeline):
            raise entry.refuse(
                ("runner",),
                f"nothing records runner {chunk.runner} on this {chunk.status} chunk: it holds no route and no visit "
                "at a runner node",
            )
        for path, at in facts:
            if current is not None and at < current.entered:
                raise entry.refuse(path, "a status fact cannot be dated before the visit it belongs to")
        for position, question in enumerate(questions_of(chunk)):
            if question.answer is not None and (
                instant(question.answer.at, anchor, ()) < instant(question.at, anchor, ())
            ):
                raise entry.refuse(("questions", position, "answer", "at"), "an answer cannot precede its question")
        if isinstance(chunk, Running | Ready) and current is not None and current.owner == HUB:
            raise entry.refuse(
                ("node",),
                f"a {chunk.status} chunk at hub node {current.node.name} derives delivering, not {chunk.status}",
            )
        if isinstance(chunk, WaitingOnHuman) and chunk.decision is not None and current is not None:
            self._check_decision(entry, world, current.node.name, current.node.judged_by)
        for path, message in delivery.graph_refusals(chunk, structure, timeline):
            raise entry.refuse(path, message)
        try:
            placed, _ = delivery.place_bounces(chunk, structure, timeline)
        except DeliveryRefusal as exc:
            raise entry.refuse(exc.path, str(exc)) from None
        for path, message in delivery.landing_refusals(chunk, placed):
            raise entry.refuse(path, message)
        return timeline

    def _check_decision(self, entry: _Entry, world: _World, node: str, judged_by: str) -> None:
        chunk = cast(WaitingOnHuman, entry.chunk)
        assert chunk.decision is not None
        imposed = chunk.decision.imposed_by
        if imposed is None:
            if judged_by != "human":
                raise entry.refuse(("decision",), f"node {node} is judged by no human, so no gate waits there")
            return
        runner = world.runner(imposed)
        if runner is None and world.snapshot.known:
            raise entry.refuse(("decision", "imposed_by"), f"unresolved runner reference {imposed}")
        if runner is not None and node not in runner.gates:
            raise entry.refuse(("decision", "imposed_by"), f"runner {imposed} imposes no gate at node {node}")

    def _people(self, entry: _Entry, world: _World) -> dict[str, str]:
        chunk = entry.chunk
        wanted: list[tuple[Path, str]] = []
        if isinstance(chunk, Paused):
            wanted.append((("paused", "by"), chunk.paused.by))
        if isinstance(chunk, Stopped):
            wanted.append((("stopped", "by"), chunk.stopped.by))
        if isinstance(chunk, NeedsHuman) and chunk.takeover is not None:
            wanted.append((("takeover", "by"), chunk.takeover.by))
        wanted += [
            (("questions", position, "answer", "by"), question.answer.by)
            for position, question in enumerate(questions_of(chunk))
            if question.answer is not None
        ]
        usernames: dict[str, str] = {}
        for path, key in wanted:
            username = world.username(key)
            if username is None:
                raise entry.refuse(path, f"unresolved person reference {key}")
            usernames[key] = username
        return usernames

    def _work(self, entry: _Entry, world: _World, sources: frozenset[str]) -> tuple[WorkRef, ...]:
        refs: list[WorkRef] = []
        names = entry.chunk.work
        for index, key in enumerate(names):
            path = ("work", index)
            declared = world.declared("issue", key)
            hub_item = world.declared("hub_item", key)
            snapshot = world.snapshot
            if world.names_hub_item(key):
                if len(names) > 1:
                    raise entry.refuse(path, f"hub item {key} is named beside other work")
                self._check_hub_item(entry, world, hub_item if isinstance(hub_item, HubItem) else None)
                refs.append(WorkRef("hub_item", key, HUB_SOURCE))
                continue
            held = snapshot.issues.get(key)
            if isinstance(declared, Issue):
                repo = world.repository(declared.repo)
                if repo is None:
                    raise entry.refuse(path, f"unresolved repository reference {declared.repo}")
                state = declared.state
                if held is not None and "#" not in held:
                    # The backlog kind rewrites the bare number in this same apply.
                    held = issue_ledger_id(repo, held)
            elif held is not None:
                if "#" not in held:
                    raise entry.refuse(path, f"issue {key} was written by an older build; re-apply the backlog")
                repo, state = held.rsplit("#", 1)[0], None
            else:
                raise entry.refuse(path, f"unresolved work reference {key}")
            linked = sorted(source for source in sources if world.locator(source) == repo)
            if not linked:
                raise entry.refuse(path, f"no work source at {repo} is linked to project {_project(entry)}")
            if len(linked) > 1:
                raise entry.refuse(
                    path, f"work sources {', '.join(linked)} at {repo} are all linked to project {_project(entry)}"
                )
            refs.append(WorkRef("issue", key, linked[0], repo, held, state))
        return tuple(refs)

    def _check_hub_item(self, entry: _Entry, world: _World, item: HubItem | None) -> None:
        """Refuse a chunk whose graph, project, or urgency differs from what the hub minted for its hub item."""
        graph = _graph_of(entry, world)
        if graph != world.default_graph:
            raise entry.refuse(
                ("graph",),
                f"the hub mints a hub item's chunk on graph {world.default_graph}, not {graph}",
            )
        if item is None:
            return
        project = _project(entry)
        if item.project != project:
            raise entry.refuse(
                ("project",) if entry.chunk.project else (),
                f"the hub mints this hub item's chunk in project {item.project}, not {project}",
            )
        minted = item.urgency or world.snapshot.default_urgency
        urgency = entry.chunk.urgency or entry.defaults_urgency or world.snapshot.default_urgency
        if minted != urgency:
            raise entry.refuse(
                ("urgency",) if entry.chunk.urgency else (),
                f"the hub mints this hub item's chunk at urgency {minted}, not {urgency}",
            )

    def _check_work(self, resolved: Sequence["_Resolved"], world: _World) -> None:
        holders: dict[str, str] = {}
        for item in resolved:
            if item.entry.chunk.status in FINISHED:
                continue
            for index, ref in enumerate(item.work):
                other = holders.setdefault(ref.key, item.entry.chunk.key)
                if other != item.entry.chunk.key:
                    raise item.entry.refuse(("work", index), f"issue {ref.key} is already held by chunk {other}")
        creating = [item for item in resolved if _action(item, world.snapshot) == "create"]
        held = {
            ref.key: ref.held
            for item in creating
            if item.entry.chunk.status in FINISHED
            for ref in item.work
            if ref.held is not None
        }
        states: Mapping[str, str] = self._reader.issue_states(held) if held else {}
        for item in creating:
            if item.entry.chunk.status not in FINISHED:
                continue
            for index, ref in enumerate(item.work):
                if ref.kind == "hub_item":
                    continue
                state = states.get(ref.key, ref.state)
                if state != "closed":
                    raise item.entry.refuse(
                        ("work", index),
                        f"issue {ref.key} is open on the forge, so a {item.entry.chunk.status} chunk would "
                        "leave it for a later ingest to mint a second chunk",
                    )
        self._check_holders(creating, world)

    def _check_holders(self, creating: Sequence["_Resolved"], world: _World) -> None:
        """Refuse a live chunk's issue that another chunk the env holds, itself still live, already names."""
        wanted = {
            (ref.source, _number(ref)): item
            for item in creating
            if item.entry.chunk.status not in FINISHED
            for ref in item.work
            if ref.held is not None
        }
        holders: Mapping[tuple[str, str], Sequence[str]] = self._reader.holders(set(wanted)) if wanted else {}
        ids = {chunk_id for found in holders.values() for chunk_id in found}
        states: Mapping[str, HeldChunk] = self._reader.held(ids, None) if ids else {}
        for found, chunk_ids in holders.items():
            item = wanted[found]
            own = world.snapshot.chunks.get(item.entry.chunk.key)
            for chunk_id in chunk_ids:
                if own is not None and own.minted_id == chunk_id:
                    continue
                if chunk_id in states and derive_status(states[chunk_id]) in FINISHED:
                    continue
                index = next(i for i, ref in enumerate(item.work) if (ref.source, _number(ref)) == found)
                raise item.entry.refuse(
                    ("work", index), f"issue {item.work[index].key} is held by live chunk {chunk_id}"
                )

    def _intention(
        self,
        item: "_Resolved",
        world: _World,
        held: Mapping[str, HeldChunk],
        mirrors: Mapping[str, HeldMirror],
    ) -> tuple[Intention, list[Difference]]:
        chunk, snapshot = item.entry.chunk, world.snapshot
        ledger = snapshot.chunks.get(chunk.key)
        hub = next((ref for ref in item.work if ref.kind == "hub_item"), None)
        chunk_id = _held_id(item, snapshot)
        state = held.get(chunk_id) if chunk_id is not None else None
        if hub is None:
            action = _action(item, snapshot)
            if action == "create":
                found = delivery.pull_differences(chunk.key, item.pulls, held_chunk=False)
                if found:
                    return _unwritten(chunk), found
                reserved = ledger.minted_id if ledger and ledger.state == "pending" else None
                return self._write(item, "create", reserved, snapshot), []
            assert ledger is not None
            if action == "adopt" and (item.mirror is None or state is None):
                return Intention("chunk", chunk.key, "adopt", context={"record": chunk, "id": ledger.minted_id}), []
            if state is None:
                raise item.entry.refuse(
                    (), f"chunk {chunk.key} is recorded as {ledger.minted_id} but the store lost it"
                )
            return self._compare(item, state, "adopt" if action == "adopt" else "unchanged", snapshot, mirrors)
        if chunk_id is not None and state is None:
            raise item.entry.refuse(("work", 0), f"the chunk {chunk_id} the hub minted for hub item {hub.key} is gone")
        if state is not None and snapshot.hub_item_chunks.get(hub.key) != state.chunk_id:
            return self._compare(item, state, "unchanged", snapshot, mirrors, foreign=True)
        if state is None or (not state.touched and not (ledger is not None and ledger.state == "done")):
            found = delivery.pull_differences(chunk.key, item.pulls, held_chunk=False)
            if found:
                return _unwritten(chunk), found
            reserved = ledger.minted_id if ledger is not None and ledger.state == "pending" else chunk_id
            return self._write(item, "adopt-write", reserved, snapshot, hub.key), []
        matches = "unchanged" if ledger is not None and ledger.state == "done" else "adopt"
        return self._compare(item, state, matches, snapshot, mirrors)

    def _write(
        self,
        item: "_Resolved",
        action: str,
        reserved: str | None,
        snapshot: ActivitySnapshot,
        hub_item: str | None = None,
    ) -> Intention:
        chunk = item.entry.chunk
        context: dict[str, object] = {
            "record": chunk,
            "id": reserved,
            "project": item.project,
            "urgency": item.urgency,
            "graph": item.graph,
            "work": item.work,
            "usernames": item.usernames,
            "contents": item.contents,
            "after": tuple(chunk.after),
            "pulls": item.pulls,
            # Written only with its chunk, so one an earlier apply wrote is held and not sent again.
            "send": tuple(pull for pull in item.pulls if pull.held is None),
            "usage": item.usage,
        }
        if item.workspace is not None:
            context["workspace"] = item.workspace
        if hub_item is not None:
            context["hub_item"] = hub_item
        if item.self_runner is not None:
            context["self"] = item.self_runner
        if item.mirror is not None:
            context["mirror"] = item.mirror
        return Intention("chunk", chunk.key, action, context=context)

    def _compare(
        self,
        item: "_Resolved",
        state: HeldChunk,
        matches: str,
        snapshot: ActivitySnapshot,
        mirrors: Mapping[str, HeldMirror],
        *,
        foreign: bool = False,
    ) -> tuple[Intention, list[Difference]]:
        """Compare a held chunk on every declared field; ``matches`` is the action when nothing differs.

        ``foreign`` says the hub minted the declared hub item another chunk than this one."""
        entry = item.entry
        chunk = entry.chunk
        declared = Declared(
            chunk,
            chunk.graph or entry.defaults_graph,
            chunk.project or entry.defaults_project,
            chunk.urgency or entry.defaults_urgency,
            [
                (ref.key, ref.source, ("" if foreign else None) if ref.kind == "hub_item" else _number(ref))
                for ref in item.work
            ],
            item.usernames,
            item.contents,
            item.usage,
        )
        found = [*differences(declared, state), *delivery.pull_differences(chunk.key, item.pulls, held_chunk=True)]
        context: dict[str, object] = {"record": chunk, "id": state.chunk_id}
        owed: MirrorPlan | None = None
        if item.mirror is not None:
            owed, runner_side = self._owed(item.mirror, state, snapshot, mirrors)
            found += runner_side
        if found:
            return Intention("chunk", chunk.key, "unreconciled", context=context), found
        if owed is not None:
            context |= {"mirror": owed, "graph": item.graph, "work": item.work}
            if matches == "unchanged" and owed.write != "ledger":
                matches = "mirror"
        return Intention("chunk", chunk.key, matches, context=context), found

    def _owed(
        self,
        mirror: MirrorPlan,
        state: HeldChunk,
        snapshot: ActivitySnapshot,
        mirrors: Mapping[str, HeldMirror],
    ) -> tuple[MirrorPlan | None, list[Difference]]:
        """What of a held chunk's mirror the env lacks, and how what it holds differs from the declaration."""
        key = mirror.chunk.key
        entry = snapshot.mirrors.get(key)
        hub = snapshot.chunks.get(key)
        recorded = entry or hub
        questions = tuple(
            OpenQuestion(question.question_id, question.text, question.options, question.at)
            for question in state.questions
            if question.answer is None
        )
        plan = replace(mirror, questions=questions, created_at=None if recorded is None else recorded.created_at)
        held = None if entry is None else mirrors.get(str(entry.minted_id))
        if entry is None or held is None:
            return plan, []
        anchor = datetime.fromisoformat(entry.created_at)
        found = mirror_differences(plan, held, chunk_id=state.chunk_id, anchor=anchor)
        if plan.transcript is not None and session_lost(
            held.session, session_content(plan.transcript, chunk_id=state.chunk_id, at=anchor)
        ):
            return replace(plan, write="session"), found
        return (replace(plan, write="ledger") if entry.state == "pending" else None), found


@dataclass(frozen=True)
class _Resolved:
    entry: _Entry
    project: str
    urgency: str
    graph: str
    work: tuple[WorkRef, ...]
    usernames: Mapping[str, str]
    contents: Mapping[int, str]
    anchor: datetime
    timeline: Timeline | None
    #: Each declared pull request as its forge seed item, with the forge's answer once checked.
    pulls: tuple[PlannedPull, ...] = ()
    #: The mirror the chunk owes the env's runner: one run by ``self``, with a visit at a runner node.
    mirror: MirrorPlan | None = None
    self_runner: SelfRunner | None = None
    usage: tuple[PlannedUsage, ...] = ()
    #: The workspace a chunk declaring environments records its route in.
    workspace: str | None = None


def _unwritten(chunk: Chunk) -> Intention:
    """A chunk to be written that is not, since what the forge holds of it differs from its declaration."""
    return Intention("chunk", chunk.key, "unreconciled", context={"record": chunk, "unwritten": True})


def _check_environments(resolved: Sequence[_Resolved]) -> None:
    """Refuse an environment another declared chunk's live route already holds in the same workspace."""
    holders: dict[tuple[str, str], str] = {}
    for item in resolved:
        chunk = item.entry.chunk
        for index, name in enumerate(environments_of(chunk)):
            other = holders.setdefault((str(item.workspace), name), chunk.key)
            if other != chunk.key:
                raise item.entry.refuse(
                    ("environments", index), f"environment {name} is already held by chunk {other} in {item.workspace}"
                )


def _hold_dependents(resolved: Sequence[_Resolved], intentions: list[Intention], found: list[Difference]) -> None:
    """Leave unwritten each chunk to be written that comes ``after`` one left unwritten, the chain through."""
    writes = {"create", "adopt-write"}
    position = {item.entry.chunk.key: index for index, item in enumerate(resolved)}
    held_back = {intention.key for intention in intentions if intention.context.get("unwritten")}
    changed = bool(held_back)
    while changed:
        changed = False
        for index, item in enumerate(resolved):
            chunk = item.entry.chunk
            if intentions[index].action not in writes:
                continue
            blocked = [(at, name) for at, name in enumerate(chunk.after) if name in held_back and name in position]
            if blocked:
                at, name = blocked[0]
                intentions[index] = _unwritten(chunk)
                found.append(Difference("chunk", chunk.key, f"after.{at}", None, name))
                held_back.add(chunk.key)
                changed = True


def _action(item: _Resolved, snapshot: ActivitySnapshot) -> str:
    """``create`` a chunk the store lacks, ``adopt`` one it holds that its ledger never marked done, else ``held``."""
    ledger = snapshot.chunks.get(item.entry.chunk.key)
    if ledger is None or ledger.minted_id is None or ledger.minted_id not in snapshot.held:
        return "create"
    return "held" if ledger.state == "done" else "adopt"


def _held_id(item: _Resolved, snapshot: ActivitySnapshot) -> str | None:
    """The id of the chunk the env may already hold for this declaration: the one its ledger row names, else the one
    the hub minted for the hub item it adopts."""
    ledger = snapshot.chunks.get(item.entry.chunk.key)
    if ledger is not None and ledger.minted_id is not None and ledger.minted_id in snapshot.held:
        return ledger.minted_id
    hub = next((ref for ref in item.work if ref.kind == "hub_item"), None)
    return None if hub is None else snapshot.hub_item_chunks.get(hub.key)


def _events_name_self(documents: Sequence[Document]) -> bool:
    return any(
        event.runner == SELF for document in documents for event in cast(ActivityFixture, document.fixture).events
    )


def _references(entries: Sequence[_Entry], documents: Sequence[Document], events: frozenset[str]) -> References:
    """The keys the declarations name, which bound what the snapshot reads."""
    chunks: set[str] = set()
    work: set[str] = set()
    runners: set[str] = set()
    people: set[str] = set()
    for document in documents:
        for event in cast(ActivityFixture, document.fixture).events:
            if event.chunk is not None:
                chunks.add(event.chunk)
            if event.runner is not None:
                runners.add(event.runner)
    for entry in entries:
        chunk = entry.chunk
        chunks.update((chunk.key, *chunk.after))
        work.update(chunk.work)
        people.update(commit.author for pull in chunk.pull_requests for commit in pull.commits)
        if chunk.runner is not None:
            runners.add(chunk.runner)
        if isinstance(chunk, WaitingOnHuman) and chunk.decision is not None and chunk.decision.imposed_by is not None:
            runners.add(chunk.decision.imposed_by)
        people.update(question.answer.by for question in questions_of(chunk) if question.answer is not None)
        if isinstance(chunk, Paused):
            people.add(chunk.paused.by)
        if isinstance(chunk, Stopped):
            people.add(chunk.stopped.by)
        if isinstance(chunk, NeedsHuman) and chunk.takeover is not None:
            people.add(chunk.takeover.by)
    transcripts = any(entry.chunk.transcript is not None for entry in entries)
    return References(frozenset(chunks), frozenset(work), frozenset(runners), frozenset(people), transcripts, events)


def _undeclared_hosts(runners: frozenset[str], declarations: DeclarationView) -> frozenset[str]:
    declared = (declarations.resolve("runner", key, {}) for key in runners)
    hosts = {item.host for item in declared if isinstance(item, Runner) and item.host is not None}
    return frozenset(key for key in hosts if declarations.resolve("host", key, {}) is None)


def _graph_of(entry: _Entry, world: _World) -> str:
    """The graph ``entry``'s chunk is minted on: its own, else its fixture's default, else the tenant's default graph.
    The hub mints a hub item's chunk, so its fixture's default never decides that one."""
    if entry.chunk.graph:
        return entry.chunk.graph
    if entry.defaults_graph and not any(world.names_hub_item(key) for key in entry.chunk.work):
        return entry.defaults_graph
    return world.default_graph


def _project(entry: _Entry) -> str:
    return entry.chunk.project or entry.defaults_project or DEFAULT_PROJECT


def _number(ref: WorkRef) -> str:
    return (ref.held or "").rsplit("#", 1)[-1]


_NOMINAL = datetime(2000, 1, 1, tzinfo=UTC)


def _check_time(value: str, path: Path) -> None:
    instant(value, _NOMINAL, path)


__all__ = ["ActivityHandler", "WorkRef"]
