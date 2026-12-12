"""Declaration-aware, offline fixture identity rewriting."""

from collections import defaultdict
from collections.abc import Sequence
from copy import deepcopy
from typing import overload

from .models import (
    ActivityFixture,
    BacklogFixture,
    Claimed,
    CodebaseFixture,
    Fixture,
    GardeningFixture,
    GraphsFixture,
    Runner,
    RunnersFixture,
    ShellFixture,
)


def generated_event_key(fixture_name: str, index: int, prefix: str = "") -> str:
    """Return the identity of a generated event without changing the filler seed."""
    return f"{prefix}{fixture_name}#generated-{index}"


def prefix_fixtures(fixtures: Sequence[Fixture], prefix: str) -> list[Fixture]:
    """Copy and rewrite a complete set of fixture declarations and their references."""
    declarations: dict[str, set[str]] = defaultdict(set)
    for f in fixtures:
        if isinstance(f, ShellFixture):
            for kind, records, field in (
                ("secret", f.secrets, "name"),
                ("credential", f.credentials, "slug"),
                ("source", f.work_sources, "slug"),
                ("repository", f.repositories, "slug"),
                ("project", f.projects, "slug"),
                ("urgency", f.urgencies, "slug"),
                ("person", f.people, "key"),
            ):
                declarations[kind].update(getattr(record, field) for record in records)
        elif isinstance(f, BacklogFixture):
            declarations["work"].update(x.key for x in [*f.issues, *f.hub_items])
        elif isinstance(f, GraphsFixture):
            declarations["graph"].update(str(x.definition["name"]) for x in f.graphs)
        elif isinstance(f, GardeningFixture):
            declarations["scope"].update(x.slug for x in f.scopes)
            declarations["routine"].update(
                identity for x in f.routines if (identity := x.slug if x.slug is not None else x.name) is not None
            )
        elif isinstance(f, RunnersFixture):
            declarations["host"].update(x.key for x in f.hosts)
            declarations["runner"].update(x.key for x in f.runners if x.key != "self")
            for holder in [*f.hosts, *f.runners]:
                declarations["subscription"].update(x.slug for x in holder.subscriptions or [])
        elif isinstance(f, ActivityFixture):
            declarations["chunk"].update(x.key for x in f.chunks)

    @overload
    def ref(value: str, kind: str) -> str: ...

    @overload
    def ref(value: None, kind: str) -> None: ...

    @overload
    def ref(value: str | None, kind: str) -> str | None: ...

    def ref(value: str | None, kind: str) -> str | None:
        return prefix + value if value is not None and value in declarations[kind] else value

    def refs(values: list[str], kind: str) -> list[str]:
        return [prefix + v if v in declarations[kind] else v for v in values]

    result = deepcopy(list(fixtures))
    for f in result:
        if isinstance(f, ShellFixture):
            for x in f.secrets:
                x.name = prefix + x.name
            for x in f.credentials:
                x.slug = prefix + x.slug
                x.secret = ref(x.secret, "secret")
            for x in f.work_sources:
                x.slug = prefix + x.slug
                x.credential = ref(x.credential, "credential")
                owner, sep, name = x.locator.rpartition("/")
                x.locator = owner + sep + prefix + name
            for x in f.repositories:
                x.slug = prefix + x.slug
                x.repo = prefix + x.repo
                x.credential = ref(x.credential, "credential")
            for x in f.projects:
                x.slug = prefix + x.slug
                x.sources = refs(x.sources, "source")
                x.repositories = refs(x.repositories, "repository")
                if x.landing_order is not None:
                    x.landing_order = refs(x.landing_order, "repository")
                if x.repository_branches is not None:
                    x.repository_branches = {ref(k, "repository"): v for k, v in x.repository_branches.items()}
            for x in f.urgencies:
                x.slug = prefix + x.slug
            f.urgency_order = refs(f.urgency_order, "urgency")
            if f.settings:
                f.settings.default_urgency = ref(f.settings.default_urgency, "urgency")
            for x in f.people:
                x.key = prefix + x.key
                x.username = prefix + x.username
                x.email = prefix + x.email
            for x in f.invitations:
                x.key = prefix + x.key
                x.email = prefix + x.email
        elif isinstance(f, CodebaseFixture):
            f.repo.name = prefix + f.repo.name
            for x in f.history:
                x.author = ref(x.author, "person")
        elif isinstance(f, BacklogFixture):
            for x in f.labels:
                x.repo = ref(x.repo, "repository")
            for x in f.issues:
                x.key = prefix + x.key
                x.repo = ref(x.repo, "repository")
                x.author = ref(x.author, "person")
                if isinstance(x.comments, list):
                    for c in x.comments:
                        c.author = ref(c.author, "person")
                else:
                    x.comments.generate.authors = refs(x.comments.generate.authors, "person")
            for x in f.hub_items:
                x.key = prefix + x.key
                x.project = ref(x.project, "project")
                x.urgency = ref(x.urgency, "urgency")
        elif isinstance(f, GraphsFixture):
            for x in f.graphs:
                x.definition["name"] = prefix + str(x.definition["name"])
        elif isinstance(f, GardeningFixture):
            for x in f.scopes:
                x.slug = prefix + x.slug
                x.project = ref(x.project, "project")
            for x in f.routines:
                if x.slug is not None:
                    if x.name is None:
                        x.name = x.slug
                    x.slug = prefix + x.slug
                elif x.name is not None and prefix:
                    x.slug = prefix + x.name
                    x.mark_synthetic_slug()
                x.graph_name = ref(x.graph_name, "graph")
                x.default_scope_slug = ref(x.default_scope_slug, "scope")
                x.default_urgency = ref(x.default_urgency, "urgency")
                x.scopes = refs(x.scopes, "scope")
                x.project = ref(x.project, "project")
            for x in f.cadences:
                x.slug = prefix + x.slug
                x.project = ref(x.project, "project")
                for c in x.chores:
                    c.routine = ref(c.routine, "routine")
                    if isinstance(c.scopes, list):
                        c.scopes = refs(c.scopes, "scope")
                    c.urgency = ref(c.urgency, "urgency")
            for x in f.proposals:
                x.key = prefix + x.key
                x.routine = ref(x.routine, "routine")
                if x.closure:
                    x.closure.by = ref(x.closure.by, "person")
        elif isinstance(f, RunnersFixture):
            for x in [*f.hosts, *f.runners]:
                if not isinstance(x, Runner) or x.key != "self":
                    x.key = prefix + x.key
                x.name = prefix + x.name
                for s in x.subscriptions or []:
                    s.slug = prefix + s.slug
                for sample in [*x.usage_samples, *x.usage_misses]:
                    sample.subscription = ref(sample.subscription, "subscription")
            for x in f.runners:
                x.host = ref(x.host, "host")
                x.subscription = ref(x.subscription, "subscription")
                x.projects = refs(x.projects, "project")
                for b in x.bindings:
                    b.project = ref(b.project, "project")
                for d in x.declining:
                    d.subscription = ref(d.subscription, "subscription")
                for brake in (x.fleet_paused, x.local_paused, x.retired):
                    if brake:
                        brake.by = ref(brake.by, "person")
        elif isinstance(f, ActivityFixture):
            if f.defaults:
                f.defaults.project = ref(f.defaults.project, "project")
                f.defaults.graph = ref(f.defaults.graph, "graph")
                f.defaults.urgency = ref(f.defaults.urgency, "urgency")
            for x in f.chunks:
                x.key = prefix + x.key
                x.work = refs(x.work, "work")
                x.project = ref(x.project, "project")
                x.graph = ref(x.graph, "graph")
                x.urgency = ref(x.urgency, "urgency")
                x.repositories = refs(x.repositories, "repository")
                if x.runner is not None:
                    x.runner = ref(x.runner, "runner")
                x.after = refs(x.after, "chunk")
                # Every copy shares the env's repositories, so a branch takes the prefix or two copies collide on it.
                for item in x.pull_requests:
                    item.repo = ref(item.repo, "repository")
                    item.branch = prefix + item.branch
                    for c in item.commits:
                        c.author = ref(c.author, "person")
                for item in x.artifacts:
                    item.repo = ref(item.repo, "repository")
                    if item.branch is not None:
                        item.branch = prefix + item.branch
                if isinstance(x, Claimed):
                    x.environments = [prefix + name for name in x.environments]
                for field in ("paused", "stopped", "takeover"):
                    item = getattr(x, field, None)
                    if item:
                        item.by = ref(item.by, "person")
                for q in getattr(x, "questions", []):
                    if q.answer:
                        q.answer.by = ref(q.answer.by, "person")
                decision = getattr(x, "decision", None)
                if decision:
                    decision.imposed_by = ref(decision.imposed_by, "runner")
            for i, x in enumerate(f.events, 1):
                x.key = prefix + (x.key or f"{f.name}#{i}")
                x.chunk = ref(x.chunk, "chunk")
                x.runner = ref(x.runner, "runner")
    return result
