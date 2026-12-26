"""Read-only fixture application orchestration and its injected seams."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, cast

from pydantic import BaseModel

from .models import (
    ActivityFixture,
    AnyFixture,
    BacklogFixture,
    GardeningFixture,
    GraphsFixture,
    RunnersFixture,
    ShellFixture,
)
from .models.configuration import Routine
from .ordering import KIND_ORDER
from .prefix import prefix_fixtures


class ApplicationRefusal(ValueError):
    """An input cannot be applied without changing the target."""


@dataclass(frozen=True)
class Document:
    source: str
    fixture: AnyFixture
    line_for: Callable[[tuple[str | int, ...]], int] = lambda _: 1

    def location(self, path: tuple[str | int, ...] = ()) -> str:
        return f"{self.source}:{self.line_for(path)}"


@dataclass(frozen=True)
class Difference:
    kind: str
    key: str
    field: str
    env: object
    fixture: object


@dataclass(frozen=True)
class Intention:
    kind: str
    key: str
    action: str
    # Secret values can be sent by the writer but must never enter diagnostics.
    value: Mapping[str, object] = field(default_factory=dict[str, object], repr=False)
    context: Mapping[str, object] = field(default_factory=dict[str, object], repr=False)


@dataclass(frozen=True)
class ApplicationPlan:
    intentions: tuple[Intention, ...]
    differences: tuple[Difference, ...]


@dataclass(frozen=True)
class DeclarationView:
    """Same-apply declarations, indexed after prefixing, before any handler plans."""

    records: Mapping[tuple[str, str | None, str], object]

    def resolve(
        self, kind: str, key: str, held: Mapping[tuple[str, str | None, str], object], project: str | None = None
    ) -> object | None:
        identity = (kind, project, key)
        return self.records.get(identity, held.get(identity))

    def resolve_unscoped(
        self, kind: str, key: str, held: Mapping[tuple[str, str | None, str], object]
    ) -> tuple[str | None, object] | None:
        """Resolve a reference without a project only when its project is unambiguous.

        Declarations replace held records at the same identity, not records with
        the same slug in a different project.
        """
        candidates = {
            project: value
            for (record_kind, project, record_key), value in held.items()
            if record_kind == kind and record_key == key
        }
        candidates.update(
            {
                project: value
                for (record_kind, project, record_key), value in self.records.items()
                if record_kind == kind and record_key == key
            }
        )
        if len(candidates) > 1:
            raise ApplicationRefusal(f"ambiguous {kind} reference {key}: multiple projects")
        return next(iter(candidates.items()), None)

    @classmethod
    def of(cls, documents: Sequence[Document]) -> "DeclarationView":
        records: dict[tuple[str, str | None, str], object] = {}
        for document in documents:
            fixture = document.fixture
            if isinstance(fixture, ShellFixture):
                for kind, items, field in (
                    ("forge", fixture.forges, "slug"),
                    ("project", fixture.projects, "slug"),
                    ("person", fixture.people, "key"),
                    ("urgency", fixture.urgencies, "slug"),
                    ("source", fixture.work_sources, "slug"),
                    ("repository", fixture.repositories, "slug"),
                ):
                    for item in items:
                        records[(kind, None, getattr(item, field))] = item
                if fixture.settings is not None and "default_graph" in fixture.settings.model_fields_set:
                    records[("settings", None, "default_graph")] = fixture.settings
            elif isinstance(fixture, BacklogFixture):
                for kind, items in (("issue", fixture.issues), ("hub_item", fixture.hub_items)):
                    for item in items:
                        records[(kind, None, item.key)] = item
            elif isinstance(fixture, RunnersFixture):
                for host in fixture.hosts:
                    records[("host", None, host.key)] = host
                for runner in fixture.runners:
                    records[("runner", None, runner.key)] = runner
            elif isinstance(fixture, ActivityFixture):
                for chunk in fixture.chunks:
                    records[("chunk", None, chunk.key)] = chunk
            elif isinstance(fixture, GraphsFixture):
                for graph in fixture.graphs:
                    records[("graph", None, str(graph.definition["name"]))] = graph
            elif isinstance(fixture, GardeningFixture):
                for scope in fixture.scopes:
                    records[("scope", scope.project, scope.slug)] = scope
                for routine in fixture.routines:
                    key = routine.slug or routine.name
                    if key is not None:
                        records[("routine", routine.project, key)] = routine
                for run in fixture.runs:
                    records[("run", None, run.key)] = run
                for finding in fixture.findings:
                    records[("finding", None, finding.key)] = finding
        return cls(records)


class KindHandler(Protocol):
    def validate(self, documents: Sequence[Document]) -> None: ...

    def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan: ...


def _restore_presence(original: object, rewritten: object) -> None:
    if isinstance(original, BaseModel) and isinstance(rewritten, BaseModel):
        rewritten.__pydantic_fields_set__.clear()
        rewritten.__pydantic_fields_set__.update(original.model_fields_set)
        if (
            isinstance(original, Routine)
            and isinstance(rewritten, Routine)
            and original.slug is None
            and rewritten.slug is not None
        ):
            rewritten.__pydantic_fields_set__.add("slug")
        for name in type(original).model_fields:
            _restore_presence(getattr(original, name), getattr(rewritten, name))
    elif isinstance(original, list) and isinstance(rewritten, list):
        for before, after in zip(cast(list[object], original), cast(list[object], rewritten), strict=True):
            _restore_presence(before, after)


def validate_application(
    documents: Sequence[Document], handlers: Mapping[str, KindHandler], prefix: str = ""
) -> dict[str, list[Document]]:
    """Refuse an invalid document without reading anything; the prefixed documents by kind."""
    ordered = sorted(documents, key=lambda document: KIND_ORDER.index(document.fixture.kind))
    rewritten = prefix_fixtures([document.fixture for document in ordered], prefix)
    for document, fixture in zip(ordered, rewritten, strict=True):
        _restore_presence(document.fixture, fixture)
    prepared = [
        Document(document.source, cast(AnyFixture, fixture), document.line_for)
        for document, fixture in zip(ordered, rewritten, strict=True)
    ]
    groups: dict[str, list[Document]] = {}
    for document in prepared:
        groups.setdefault(document.fixture.kind, []).append(document)
    for kind, group in groups.items():
        handlers[kind].validate(group)
    return groups


def plan_application(
    documents: Sequence[Document], handlers: Mapping[str, KindHandler], prefix: str = ""
) -> ApplicationPlan:
    """Validate all kinds before invoking any handler; handlers have read-only ports."""
    groups = validate_application(documents, handlers, prefix)
    declarations = DeclarationView.of([document for group in groups.values() for document in group])
    plans = [handlers[kind].plan(group, prefix, declarations) for kind, group in groups.items()]
    return ApplicationPlan(
        tuple(intention for plan in plans for intention in plan.intentions),
        tuple(difference for plan in plans for difference in plan.differences),
    )
