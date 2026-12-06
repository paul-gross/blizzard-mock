"""Plan garden configuration and historical proposals without writing either."""

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol, cast

from pydantic import BaseModel

from .application import ApplicationPlan, ApplicationRefusal, DeclarationView, Difference, Document, Intention
from .fillers.text import generate_text
from .models import GardeningFixture, Person
from .models.configuration import Cadence, Routine
from .time import resolve_fixture_instant


def _declared(model: BaseModel) -> dict[str, object]:
    return model.model_dump(exclude_unset=True, mode="json", by_alias=True)


def _diagnostic(value: object) -> object:
    """Keep normalized timestamps comparable while making report values JSON-safe."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _diagnostic(item) for key, item in cast(dict[object, object], value).items()}
    if isinstance(value, (list, tuple)):
        return [_diagnostic(item) for item in cast(Sequence[object], value)]
    return value


def _difference(kind: str, key: str, field: str, actual: object, expected: object) -> Difference:
    return Difference(kind, key, field, _diagnostic(actual), _diagnostic(expected))


def _diffs(kind: str, key: str, model: BaseModel, held: Mapping[str, object], path: str = "") -> Iterator[Difference]:
    for name, value in _declared(model).items():
        full_name = f"{path}.{name}" if path else name
        actual = held.get(name)
        field_name = next(n for n, info in type(model).model_fields.items() if (info.alias or n) == name)
        nested: object = getattr(model, field_name)
        if isinstance(nested, BaseModel) and isinstance(actual, dict):
            yield from _diffs(kind, key, nested, cast(dict[str, object], actual), full_name)
        elif isinstance(nested, list) and isinstance(actual, list):
            items = cast(list[object], nested)
            current_items = cast(list[object], actual)
            if (
                len(items) == len(current_items)
                and all(isinstance(item, BaseModel) for item in items)
                and all(isinstance(item, dict) for item in current_items)
            ):
                for index, (item, current) in enumerate(zip(items, current_items, strict=True)):
                    yield from _diffs(
                        kind, key, cast(BaseModel, item), cast(dict[str, object], current), f"{full_name}.{index}"
                    )
            elif value != actual:
                yield _difference(kind, key, full_name, current_items, value)
        elif value != actual:
            yield _difference(kind, key, full_name, actual, value)


@dataclass(frozen=True)
class GardeningSnapshot:
    """Tenant-scoped export and batched store/identity reads.

    Proposal and closure rows are indexed by proposal id; ledger/pending ids and
    times are indexed by fixture proposal key. Person ids are indexed by fixture
    person key. Project ids are indexed by project slug.
    """

    config: Mapping[str, object]
    graphs: Mapping[str, object] = field(default_factory=dict[str, object])
    proposals: Mapping[str, Mapping[str, object]] = field(default_factory=dict[str, Mapping[str, object]])
    closures: Mapping[str, Mapping[str, object]] = field(default_factory=dict[str, Mapping[str, object]])
    person_ids: Mapping[str, str] = field(default_factory=dict[str, str])
    project_ids: Mapping[str, str] = field(default_factory=dict[str, str])
    ledger_ids: Mapping[str, str] = field(default_factory=dict[str, str])
    pending_ids: Mapping[str, str] = field(default_factory=dict[str, str])
    ledger_times: Mapping[str, str] = field(default_factory=dict[str, str])
    instant: datetime = datetime(1970, 1, 1, tzinfo=UTC)
    users: Sequence[Mapping[str, object]] = ()
    pending_routine_names: Mapping[tuple[str, str], str] = field(default_factory=dict[tuple[str, str], str])


class GardeningReader(Protocol):
    def snapshot(self, keys: frozenset[tuple[str, str]]) -> GardeningSnapshot: ...


def _time(value: str, anchor: datetime, location: str) -> datetime:
    try:
        return resolve_fixture_instant(value, anchor)
    except ValueError as exc:
        raise ApplicationRefusal(f"{location}: {exc}") from None


def _utc(value: object) -> object:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value
    if isinstance(value, datetime):
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return value


class GardeningHandler:
    def __init__(self, reader: GardeningReader, seed: int = 1, *, graph_inventory_unknown: bool = False) -> None:
        self._reader = reader
        self._seed = seed
        self._graph_inventory_unknown = graph_inventory_unknown

    def validate(self, documents: Sequence[Document]) -> None:
        seen: set[tuple[str, str | None, str]] = set()
        for document in documents:
            fixture = cast(GardeningFixture, document.fixture)
            for section, kind in (("scopes", "scope"), ("routines", "routine"), ("cadences", "cadence")):
                for index, record in enumerate(getattr(fixture, section)):
                    key = (record.slug or record.name) if kind == "routine" else record.slug
                    if not key:
                        raise ApplicationRefusal(
                            f"{document.location((section, index))}: {kind} requires a slug or name"
                        )
                    identity = (kind, record.project, key)
                    if identity in seen:
                        raise ApplicationRefusal(f"{document.location((section, index))}: duplicate {kind} {key}")
                    seen.add(identity)
            for index, proposal in enumerate(fixture.proposals):
                identity = ("proposal", None, proposal.key)
                if identity in seen:
                    raise ApplicationRefusal(
                        f"{document.location(('proposals', index))}: duplicate proposal {proposal.key}"
                    )
                seen.add(identity)

    def plan(self, documents: Sequence[Document], prefix: str, declarations: DeclarationView) -> ApplicationPlan:
        fixtures = [cast(GardeningFixture, document.fixture) for document in documents]
        keys = frozenset(
            [("proposal", proposal.key) for fixture in fixtures for proposal in fixture.proposals]
            + [("person", p.closure.by) for fixture in fixtures for p in fixture.proposals if p.closure]
            + [
                (kind, str(record.slug or record.name) if kind == "routine" else str(record.slug))
                for fixture in fixtures
                for section, kind in (("scopes", "scope"), ("routines", "routine"), ("cadences", "cadence"))
                for record in getattr(fixture, section)
            ]
        )
        snapshot = self._reader.snapshot(keys)
        person_ids = dict(snapshot.person_ids)
        users = {str(user["username"]): str(user["id"]) for user in snapshot.users}
        for (kind, project, key), record in declarations.records.items():
            if kind == "person" and project is None and isinstance(record, Person):
                person_ids.pop(key, None)
                if record.username in users:
                    person_ids[key] = users[record.username]
        project_names = set(snapshot.project_ids)
        project_names.update(
            str(row["slug"]) for row in cast(list[Mapping[str, object]], snapshot.config.get("projects", []))
        )
        project_names.update(
            key for kind, project, key in declarations.records if kind == "project" and project is None
        )
        ids_to_project = {value: key for key, value in snapshot.project_ids.items()}

        def project_of(value: object, where: str) -> str:
            if value is None:
                if len(project_names) != 1:
                    raise ApplicationRefusal(f"{where}: project is required when there is not exactly one project")
                return next(iter(project_names))
            project = ids_to_project.get(str(value), str(value))
            if project not in project_names:
                raise ApplicationRefusal(f"{where}: unresolved project reference {value}")
            return project

        held: dict[tuple[str, str, str], Mapping[str, object]] = {}
        for section, kind in (("scopes", "scope"), ("routines", "routine"), ("cadences", "cadence")):
            for row in cast(list[Mapping[str, object]], snapshot.config.get(section, [])):
                project = project_of(row.get("project"), f"held {kind}")
                key = str(row.get("slug") or row.get("name"))
                held[(kind, project, key)] = row
        declared: dict[tuple[str, str, str], BaseModel] = {}
        entries: list[tuple[Document, str, int, str, str, str, BaseModel]] = []
        for document, fixture in zip(documents, fixtures, strict=True):
            for section, kind in (("scopes", "scope"), ("routines", "routine"), ("cadences", "cadence")):
                for index, record in enumerate(getattr(fixture, section)):
                    project = project_of(record.project, document.location((section, index, "project")))
                    key = str((record.slug or record.name) if kind == "routine" else record.slug)
                    identity = (kind, project, key)
                    if identity in declared:
                        raise ApplicationRefusal(
                            f"{document.location((section, index))}: duplicate {kind} {key} in {project}"
                        )
                    declared[identity] = record
                    entries.append((document, section, index, kind, project, key, record))

        def require(kind: str, key: str | None, project: str | None, where: str) -> None:
            if key is None:
                return
            if kind in {"scope", "routine"}:
                found = (kind, cast(str, project), key) in declared or (kind, cast(str, project), key) in held
            elif kind == "graph":
                found = (
                    self._graph_inventory_unknown
                    or key in snapshot.graphs
                    or declarations.resolve(kind, key, {}) is not None
                )
            elif kind == "person":
                found = key in person_ids or declarations.resolve(kind, key, {}) is not None
            else:
                found = declarations.resolve(kind, key, {}) is not None or any(
                    row.get("slug") == key
                    for row in cast(list[Mapping[str, object]], snapshot.config.get("urgencies", []))
                )
            if not found:
                raise ApplicationRefusal(f"{where}: unresolved {kind} reference {key}")

        intentions: list[Intention] = []
        differences: list[Difference] = []
        for document, section, index, kind, project, key, model in entries:
            path = (section, index)
            if kind == "routine":
                routine = cast(Routine, model)
                require("graph", routine.graph_name, None, document.location((*path, "graph_name")))
                require("scope", routine.default_scope_slug, project, document.location((*path, "default_scope_slug")))
                for scope in routine.scopes:
                    require("scope", scope, project, document.location((*path, "scopes")))
                require("urgency", routine.default_urgency, None, document.location((*path, "default_urgency")))
            elif kind == "cadence":
                cadence = cast(Cadence, model)
                for chore in cadence.chores:
                    require("routine", chore.routine, project, document.location((*path, "chores")))
                    if isinstance(chore.scopes, list):
                        for scope in chore.scopes:
                            require("scope", scope, project, document.location((*path, "chores")))
                    require("urgency", chore.urgency, None, document.location((*path, "chores")))
            current = held.get((kind, project, key))
            value = _declared(model)
            if current is None:
                context: dict[str, object] = {"project": project}
                if kind == "routine":
                    routine = cast(Routine, model)
                    if routine.has_synthetic_slug():
                        context["synthetic_slug"] = True
                    elif routine.slug is not None and not re.fullmatch(r"[a-z0-9-]+", routine.slug):
                        raise ApplicationRefusal(
                            f"{document.location((*path, 'slug'))}: invalid routine slug {routine.slug}"
                        )
                intentions.append(Intention(kind, key, "create", value, context))
            else:
                # Project is identity, not a mutable field; the export can name it by id.
                current = dict(current)
                if "project" in value:
                    current["project"] = value["project"]
                changes = list(_diffs(kind, key, model, current))
                pending_name = snapshot.pending_routine_names.get((project, key)) if kind == "routine" else None
                recovering = (
                    pending_name is not None
                    and pending_name == value.get("name")
                    and current.get("name") in (key, pending_name)
                )
                if recovering:
                    changes = [change for change in changes if change.field != "name"]
                differences.extend(changes)
                action = "unreconciled" if changes else "unchanged"
                if not changes and recovering:
                    action = "recover" if current.get("name") != pending_name else "acknowledge"
                intentions.append(Intention(kind, key, action, value, {"project": project}))

        for document, fixture in zip(documents, fixtures, strict=True):
            for index, proposal in enumerate(fixture.proposals):
                where = document.location(("proposals", index))
                candidates = {project for kind, project, key in held if kind == "routine" and key == proposal.routine}
                candidates.update(
                    project for kind, project, key in declared if kind == "routine" and key == proposal.routine
                )
                if not candidates:
                    raise ApplicationRefusal(f"{where}: unresolved routine reference {proposal.routine}")
                if len(candidates) != 1:
                    raise ApplicationRefusal(
                        f"{where}: ambiguous routine reference {proposal.routine}: multiple projects"
                    )
                project = next(iter(candidates))
                actor = proposal.closure.by if proposal.closure else None
                require("person", actor, None, where)
                pending_id = snapshot.pending_ids.get(proposal.key)
                done_id = snapshot.ledger_ids.get(proposal.key)
                identity = pending_id or (done_id if done_id in snapshot.proposals else None)
                saved = snapshot.ledger_times.get(proposal.key) if identity else None
                anchor = datetime.fromisoformat(saved) if saved else snapshot.instant
                at = _time(proposal.at, anchor, where)
                closure = _declared(proposal.closure) if proposal.closure else None
                if proposal.closure:
                    _time(proposal.closure.at, anchor, where)
                value = {
                    "routine": proposal.routine,
                    "class": proposal.class_,
                    "at": proposal.at,
                    "title": proposal.title,
                    "body": generate_text(
                        proposal.body, seed=self._seed, prefix=prefix, key=proposal.key, field="body"
                    ),
                    "closure": closure,
                }
                for name in ("class", "title", "body"):
                    if not cast(str, value[name]).strip():
                        raise ApplicationRefusal(
                            f"{document.location(('proposals', index, name))}: {name} must not be blank"
                        )
                context: dict[str, object] = {
                    "project": project,
                    "project_id": snapshot.project_ids.get(project),
                    "closure_actor_key": actor,
                    "closure_actor_id": person_ids.get(actor) if actor else None,
                }
                if identity:
                    context["id"] = identity
                current = snapshot.proposals.get(identity or "")
                if current is None:
                    intentions.append(Intention("proposal", proposal.key, "create", value, context))
                    continue
                changes: list[Difference] = []
                for field_name, actual, expected in (
                    ("routine", current.get("routine_name"), proposal.routine),
                    ("class", current.get("class", current.get("class_")), proposal.class_),
                    ("title", current.get("title"), proposal.title),
                    ("body", current.get("body"), value["body"]),
                    ("at", _utc(current.get("created_at")), at),
                    ("project", current.get("project_id"), snapshot.project_ids.get(project)),
                ):
                    if field_name == "project" and expected is None:
                        continue
                    if actual != expected:
                        changes.append(_difference("proposal", proposal.key, field_name, actual, expected))
                if "closure" in proposal.model_fields_set:
                    actual_closure = snapshot.closures.get(identity or "")
                    expected_closure = (
                        None
                        if closure is None
                        else {
                            "closure": closure["kind"],
                            "item_outcome": closure.get("item_outcome"),
                            "closed_by": person_ids.get(cast(str, actor)),
                            "closed_at": _time(cast(str, closure["at"]), anchor, where),
                        }
                    )
                    normalized = (
                        None
                        if actual_closure is None
                        else {
                            "closure": actual_closure.get("closure"),
                            "item_outcome": actual_closure.get("item_outcome"),
                            "closed_by": actual_closure.get("closed_by"),
                            "closed_at": _utc(actual_closure.get("closed_at")),
                        }
                    )
                    if normalized != expected_closure:
                        changes.append(_difference("proposal", proposal.key, "closure", normalized, expected_closure))
                differences.extend(changes)
                action = (
                    "unreconciled" if changes else ("unchanged" if proposal.key in snapshot.ledger_ids else "adopt")
                )
                intentions.append(Intention("proposal", proposal.key, action, value, context))
        return ApplicationPlan(tuple(intentions), tuple(differences))
