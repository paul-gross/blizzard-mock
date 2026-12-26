"""Shell reference and reconciliation rules over a read-only target snapshot."""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as default
from datetime import UTC, datetime
from typing import Protocol, cast

from pydantic import BaseModel

from .activity.snapshot import DEFAULT_GRAPH
from .application import ApplicationPlan, ApplicationRefusal, DeclarationView, Difference, Document, Intention
from .models import ShellFixture
from .time import resolve_fixture_instant


@dataclass(frozen=True)
class ShellSnapshot:
    """Authoritative v3 export, real credential slugs, secret names, and ledger keys."""

    config: Mapping[str, object]
    credentials: frozenset[str]
    secrets: frozenset[str]
    ledger: frozenset[tuple[str, str]]
    retired_secrets: frozenset[str] = frozenset()
    builtin_sources: frozenset[str] = frozenset()
    users: tuple[Mapping[str, object], ...] = ()
    memberships: tuple[Mapping[str, object], ...] = ()
    invitations: tuple[Mapping[str, object], ...] = ()
    store_ids: Mapping[tuple[str, str], str] | None = None
    store_times: Mapping[tuple[str, str], str] | None = None
    pending_ids: Mapping[tuple[str, str], str] | None = None
    instant: datetime = datetime(1970, 1, 1, tzinfo=UTC)
    #: The tenant's built-in role ids by name; empty on a hub from before roles.
    role_ids: Mapping[str, str] = default(default_factory=dict[str, str])


def _role(snapshot: ShellSnapshot, value: Mapping[str, object]) -> dict[str, str]:
    """The ``role_id`` of the built-in role ``value`` declares, for the rows written beside it; none before roles."""
    role_id = snapshot.role_ids.get(str(value["role"]))
    return {} if role_id is None else {"role_id": role_id}


class ShellReader(Protocol):
    def snapshot(self, keys: frozenset[tuple[str, str]]) -> ShellSnapshot: ...


_COLLECTIONS = (
    ("forges", "forge", "slug"),
    ("secrets", "secret", "name"),
    ("credentials", "credential", "slug"),
    ("work_sources", "source", "slug"),
    ("repositories", "repository", "slug"),
    ("projects", "project", "slug"),
    ("urgencies", "urgency", "slug"),
)


def _records(documents: Sequence[Document]):
    for document in documents:
        fixture = cast(ShellFixture, document.fixture)
        for collection, kind, key_field in _COLLECTIONS:
            for index, record in enumerate(getattr(fixture, collection)):
                yield document, collection, index, kind, getattr(record, key_field), record


def _declared(model: BaseModel) -> dict[str, object]:
    # exclude_unset recurses, retaining explicit null at every depth.
    return model.model_dump(exclude_unset=True, mode="json", by_alias=True)


def _diffs(kind: str, key: str, model: BaseModel, held: Mapping[str, object], path: str = "") -> Iterator[Difference]:
    declared = _declared(model)
    for field, value in declared.items():
        name = f"{path}.{field}" if path else field
        actual = held.get(field)
        model_field = next(name for name, info in type(model).model_fields.items() if (info.alias or name) == field)
        nested = getattr(model, model_field)
        if isinstance(nested, BaseModel) and isinstance(actual, dict):
            yield from _diffs(kind, key, nested, cast(dict[str, object], actual), name)
        elif value != actual:
            yield Difference(kind, key, name, actual, value)


class ShellHandler:
    def __init__(self, reader: ShellReader) -> None:
        self._reader = reader

    def validate(self, documents: Sequence[Document]) -> None:
        seen: set[tuple[str, str]] = set()
        for document in documents:
            fixture = cast(ShellFixture, document.fixture)
            for field, kind in (("people", "person"), ("invitations", "invitation")):
                for index, record in enumerate(getattr(fixture, field)):
                    identity = (kind, record.key)
                    if identity in seen:
                        raise ApplicationRefusal(
                            f"{document.location((field, index))}: duplicate {kind} key {record.key}"
                        )
                    seen.add(identity)
        for document, collection, index, kind, key, _ in _records(documents):
            if kind == "source" and key == "hub":
                raise ApplicationRefusal(
                    f"{document.location((collection, index))}: built-in source hub cannot be declared"
                )
            identity = (kind, key)
            if identity in seen:
                raise ApplicationRefusal(f"{document.location((collection, index))}: duplicate {kind} key {key}")
            seen.add(identity)

    def plan(
        self, documents: Sequence[Document], prefix: str, declarations: DeclarationView | None = None
    ) -> ApplicationPlan:
        declarations = declarations or DeclarationView({})
        entries = list(_records(documents))
        keys = frozenset(
            [(kind, key) for _, _, _, kind, key, _ in entries]
            + [
                (kind, record.key)
                for document in documents
                for field, kind in (("people", "person"), ("invitations", "invitation"))
                for record in getattr(cast(ShellFixture, document.fixture), field)
            ]
        )
        snapshot = self._reader.snapshot(keys)
        held: dict[str, dict[str, Mapping[str, object]]] = {}
        for collection, kind, _ in _COLLECTIONS:
            if kind == "secret":
                continue
            values = cast(list[Mapping[str, object]], snapshot.config.get(collection, []))
            held[kind] = {str(value["slug"]): value for value in values}
        # The export can synthesize credentials that have not been persisted.
        held["credential"] = {key: value for key, value in held["credential"].items() if key in snapshot.credentials}
        known = set(keys)
        known.update((kind, key) for kind, records in held.items() for key in records)
        known.update(("secret", key) for key in snapshot.secrets)
        known.update(("source", key) for key in snapshot.builtin_sources)

        def require(document: Document, path: tuple[str | int, ...], kind: str, key: str | None) -> None:
            if key is not None and (kind, key) not in known and declarations.resolve(kind, key, {}) is None:
                raise ApplicationRefusal(f"{document.location(path)}: unresolved {kind} reference {key}")

        for document, collection, index, kind, _, record in entries:
            path = (collection, index)
            if kind == "credential":
                require(document, (*path, "forge"), "forge", record.forge)
                require(document, (*path, "secret"), "secret", record.secret)
            elif kind in ("source", "repository"):
                require(document, (*path, "forge"), "forge", record.forge)
                require(document, (*path, "credential"), "credential", record.credential)
            elif kind == "project":
                for field, target in (
                    ("sources", "source"),
                    ("repositories", "repository"),
                    ("landing_order", "repository"),
                ):
                    for item in cast(list[str], getattr(record, field) or []):
                        require(document, (*path, field), target, item)
                for item in cast(dict[str, str], record.repository_branches or {}):
                    require(document, (*path, "repository_branches"), "repository", item)
        for document in documents:
            fixture = cast(ShellFixture, document.fixture)
            for key in fixture.urgency_order:
                require(document, ("urgency_order",), "urgency", key)
            if fixture.settings is not None:
                require(document, ("settings", "default_urgency"), "urgency", fixture.settings.default_urgency)

        intentions: list[Intention] = []
        differences: list[Difference] = []
        users = {str(row["username"]): row for row in snapshot.users}
        emails = {str(row["email"]).strip().lower(): str(row["username"]) for row in snapshot.users if row.get("email")}
        memberships = {str(row["user_id"]): row for row in snapshot.memberships}
        invitations = {str(row["invitation_id"]): row for row in snapshot.invitations}
        ids = snapshot.store_ids or {}
        pending_ids = snapshot.pending_ids or {}
        users_by_id = {str(row["id"]): row for row in snapshot.users}
        declared_usernames: set[str] = set()
        for document in documents:
            fixture = cast(ShellFixture, document.fixture)
            for index, person in enumerate(fixture.people):
                if person.username in declared_usernames:
                    raise ApplicationRefusal(
                        f"{document.location(('people', index))}: duplicate username {person.username}"
                    )
                declared_usernames.add(person.username)
                email = person.email.strip().lower()
                owner = emails.get(email)
                if owner is not None and owner != person.username:
                    raise ApplicationRefusal(
                        f"{document.location(('people', index))}: email {email} belongs to {owner}, "
                        f"not {person.username}"
                    )
                emails[email] = person.username
                held_user = users.get(person.username)
                reserved = pending_ids.get(("person", person.key))
                if reserved is not None:
                    reserved_user = users_by_id.get(reserved)
                    if reserved in invitations:
                        raise ApplicationRefusal(
                            f"pending person {person.key} identity {reserved} conflicts with an invitation"
                        )
                    conflict = next(
                        (
                            f"{kind} {key}"
                            for (kind, key), identity in ids.items()
                            if identity == reserved and (kind, key) != ("person", person.key)
                        ),
                        None,
                    )
                    if conflict is not None:
                        raise ApplicationRefusal(
                            f"pending person {person.key} identity {reserved} conflicts with {conflict}"
                        )
                    if reserved_user is not None and reserved_user.get("username") != person.username:
                        raise ApplicationRefusal(
                            f"pending person {person.key} identity {reserved} belongs to username "
                            f"{reserved_user.get('username')}, not {person.username}"
                        )
                    if held_user is not None and held_user["id"] != reserved:
                        raise ApplicationRefusal(
                            f"pending person {person.key} reserved identity {reserved} conflicts with username "
                            f"{person.username} owned by {held_user['id']}"
                        )
                value = _declared(person)
                value["email"] = email
                if held_user is None:
                    intentions.append(Intention("person", person.key, "create", value, _role(snapshot, value)))
                    continue
                identity = str(held_user["id"])
                changes = [
                    Difference("person", person.key, field, held_user.get(field), value[field])
                    for field in ("display_name", "email")
                    if held_user.get(field) != value[field]
                ]
                membership = memberships.get(identity)
                if membership is not None and membership.get("role") is None:
                    membership = None
                if membership is not None and membership.get("role") != value["role"]:
                    changes.append(Difference("person", person.key, "role", membership.get("role"), value["role"]))
                differences.extend(changes)
                action = (
                    "unreconciled"
                    if changes
                    else ("unchanged" if ("person", person.key) in snapshot.ledger else "adopt")
                )
                intentions.append(
                    Intention(
                        "person",
                        person.key,
                        action,
                        value,
                        {"id": identity, "membership_missing": membership is None, **_role(snapshot, value)},
                    )
                )
            for invitation in fixture.invitations:
                value = _declared(invitation)
                value["email"] = invitation.email.strip().lower()
                value["expires"] = invitation.expires
                saved = (snapshot.store_times or {}).get(("invitation", invitation.key))
                anchor = datetime.fromisoformat(saved) if saved is not None else snapshot.instant
                try:
                    at = resolve_fixture_instant(invitation.at, anchor)
                    expires = resolve_fixture_instant(invitation.expires, anchor)
                except ValueError as exc:
                    raise ApplicationRefusal(f"{document.location(('invitations',))}: {exc}") from None
                identity = ids.get(("invitation", invitation.key))
                held_invitation = invitations.get(identity or "")
                if held_invitation is None:
                    intentions.append(Intention("invitation", invitation.key, "create", value, _role(snapshot, value)))
                else:
                    changes = [
                        Difference("invitation", invitation.key, field, held_invitation.get(field), value[field])
                        for field in ("email", "role")
                        if held_invitation.get(field) != value[field]
                    ]
                    for field, expected, expression in (
                        ("created_at", at, invitation.at),
                        ("expires_at", expires, invitation.expires),
                    ):
                        if expression == "now" or expression.startswith(("+", "-")):
                            continue
                        actual = held_invitation.get(field)
                        if isinstance(actual, datetime):
                            actual = actual.replace(tzinfo=UTC) if actual.tzinfo is None else actual.astimezone(UTC)
                        if actual != expected:
                            changes.append(
                                Difference("invitation", invitation.key, field, str(actual), expected.isoformat())
                            )
                    differences.extend(changes)
                    action = (
                        "unreconciled"
                        if changes
                        else ("unchanged" if ("invitation", invitation.key) in snapshot.ledger else "adopt")
                    )
                    intentions.append(Intention("invitation", invitation.key, action, value, {"id": identity}))
        for document, collection, index, kind, key, record in entries:
            if kind == "secret" and key in snapshot.retired_secrets:
                raise ApplicationRefusal(f"{document.location((collection, index))}: secret {key} is retired")
            exists = key in snapshot.secrets if kind == "secret" else key in held[kind]
            declared = _declared(record)
            if not exists:
                intentions.append(Intention(kind, key, "create", declared, declared if kind == "repository" else {}))
            elif kind == "secret":
                intentions.append(Intention(kind, key, "unchanged" if (kind, key) in snapshot.ledger else "adopt"))
            elif (kind, key) in {("project", "default"), ("urgency", "standard")} and (
                kind,
                key,
            ) not in snapshot.ledger:
                intentions.append(Intention(kind, key, "adopt-default", declared))
            else:
                record_differences = list(_diffs(kind, key, record, held[kind][key]))
                differences.extend(record_differences)
                if record_differences and (kind, key) not in snapshot.ledger:
                    intentions.append(Intention(kind, key, "adopt", context=declared if kind == "repository" else {}))
                intentions.append(
                    Intention(
                        kind,
                        key,
                        "unreconciled"
                        if record_differences
                        else ("unchanged" if (kind, key) in snapshot.ledger else "adopt"),
                        context=declared if kind == "repository" else {},
                    )
                )

        current_order = cast(list[str], snapshot.config.get("urgency_order") or [])
        declared_order: list[str] = []
        for document in documents:
            fixture = cast(ShellFixture, document.fixture)
            if fixture.settings is not None:
                settings = fixture.settings
                if "default_graph" in settings.model_fields_set and settings.default_graph is None:
                    # The hub answers a null with the packaged name, so a rerun compares against that.
                    settings = settings.model_copy(update={"default_graph": DEFAULT_GRAPH})
                current = cast(Mapping[str, object], snapshot.config.get("settings") or {})
                # The tenant's settings are shared, so a prefixed apply writes none of them.
                written: set[str] = set() if prefix else {"default_graph"}
                if not prefix and ("urgency", settings.default_urgency) in keys:
                    written.add("default_urgency")
                settings_differences = list(_diffs("settings", "settings", settings, current))
                edit = {d.field: d.fixture for d in settings_differences if d.field in written}
                if edit:
                    intentions.append(Intention("settings", "settings", "edit", edit))
                differences.extend(d for d in settings_differences if d.field not in written)
            elif "settings" in fixture.model_fields_set and snapshot.config.get("settings") is not None:
                differences.append(Difference("settings", "settings", "settings", snapshot.config["settings"], None))
            for key in fixture.urgency_order or ():
                if ("urgency", key) in known and key not in declared_order:
                    declared_order.append(key)
        if set(current_order) <= {"standard"}:
            # A fresh tenant's order holds only the built-in urgency, so the declared order wins outright.
            planned_order = declared_order + [key for key in current_order if key not in declared_order]
        else:
            planned_order = current_order + [
                key for key in declared_order if key not in held["urgency"] and key not in current_order
            ]
            # Compare with the order this apply leaves, so a difference is reported on the apply that leaves it.
            placed = [key for key in declared_order if key in planned_order]
            if placed != declared_order or placed != [key for key in planned_order if key in placed]:
                differences.append(
                    Difference("urgency_order", "urgency_order", "urgency_order", planned_order, declared_order)
                )
        if planned_order != current_order:
            intentions.append(Intention("urgency_order", "urgency_order", "edit", {"urgency_order": planned_order}))
        return ApplicationPlan(tuple(intentions), tuple(differences))
