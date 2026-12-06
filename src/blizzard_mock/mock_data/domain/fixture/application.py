"""Read-only fixture application orchestration and its injected seams."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, cast

from pydantic import BaseModel

from .models import AnyFixture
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


class KindHandler(Protocol):
    def validate(self, documents: Sequence[Document]) -> None: ...

    def plan(self, documents: Sequence[Document], prefix: str) -> ApplicationPlan: ...


def _restore_presence(original: object, rewritten: object) -> None:
    if isinstance(original, BaseModel) and isinstance(rewritten, BaseModel):
        rewritten.__pydantic_fields_set__.clear()
        rewritten.__pydantic_fields_set__.update(original.model_fields_set)
        for name in type(original).model_fields:
            _restore_presence(getattr(original, name), getattr(rewritten, name))
    elif isinstance(original, list) and isinstance(rewritten, list):
        for before, after in zip(cast(list[object], original), cast(list[object], rewritten), strict=True):
            _restore_presence(before, after)


def validate_application(
    documents: Sequence[Document], handlers: Mapping[str, KindHandler], prefix: str = ""
) -> dict[str, list[Document]]:
    """Refuse an unsupported kind or an invalid document without reading anything; the prefixed documents by kind."""
    ordered = sorted(documents, key=lambda document: KIND_ORDER.index(document.fixture.kind))
    for document in ordered:
        if document.fixture.kind not in handlers:
            raise ApplicationRefusal(f"{document.location(('kind',))}: kind {document.fixture.kind} is not yet applied")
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
    plans = [handlers[kind].plan(group, prefix) for kind, group in groups.items()]
    return ApplicationPlan(
        tuple(intention for plan in plans for intention in plan.intentions),
        tuple(difference for plan in plans for difference in plan.differences),
    )
