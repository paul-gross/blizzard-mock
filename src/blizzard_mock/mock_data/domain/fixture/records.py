"""Pure composition of fixture store facts and ledger reservations."""

from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime

from ..facts import FactRow
from .application import Intention
from .persistence import LedgerEntry, StoreBatch
from .time import resolve_invitation_time


def _work(
    intentions: Sequence[Intention],
    tenant: str,
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
) -> Iterator[tuple[Intention, LedgerEntry | None]]:
    for item in intentions:
        repair = item.kind == "person" and item.action == "unchanged" and item.context.get("membership_missing")
        if (item.kind not in {"person", "invitation"} or item.action in {"unchanged", "unreconciled"}) and not repair:
            continue
        previous = ledger.get((tenant, item.kind, item.key, "hub"))
        if item.action == "create" and previous is not None and previous.state == "done":
            previous = None
        yield item, previous


def entropy_requests(
    intentions: Sequence[Intention],
    tenant: str,
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
) -> tuple[tuple[str, str, str, bool], ...]:
    requests: list[tuple[str, str, str, bool]] = []
    for item, previous in _work(intentions, tenant, ledger):
        needs_id = not item.context.get("id") and not (previous and previous.minted_id)
        if needs_id or (item.kind == "invitation" and item.action == "create"):
            requests.append(
                (
                    item.kind,
                    item.key,
                    ("usr" if item.kind == "person" else "inv") if needs_id else "",
                    item.kind == "invitation" and item.action == "create",
                )
            )
    return tuple(requests)


def compose_store_batch(
    intentions: Sequence[Intention],
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    tenant: str,
    instant: datetime,
    identities: Mapping[tuple[str, str], str],
    token_hashes: Mapping[tuple[str, str], str],
) -> StoreBatch:
    timestamp = instant.isoformat()
    rows: list[FactRow] = []
    entries: list[LedgerEntry] = []
    for item, previous in _work(intentions, tenant, ledger):
        identity = str(
            item.context.get("id") or (previous.minted_id if previous else "") or identities[(item.kind, item.key)]
        )
        entry = LedgerEntry(
            tenant,
            item.kind,
            item.key,
            "hub",
            identity,
            None,
            "pending",
            previous.created_at if previous else timestamp,
        )
        entries.append(entry)
        if item.kind == "person":
            if item.action == "create":
                rows.append(
                    FactRow(
                        "users",
                        {
                            "id": identity,
                            "username": item.value["username"],
                            "display_name": item.value["display_name"],
                            "email": item.value["email"],
                            "created_at": instant,
                        },
                    )
                )
            if item.action == "create" or item.context.get("membership_missing"):
                rows.append(
                    FactRow(
                        "membership_facts",
                        {
                            "tenant_id": tenant,
                            "user_id": identity,
                            "role": item.value["role"],
                            "set_at": instant,
                            "set_by": "operator",
                        },
                    )
                )
        elif item.action == "create":
            anchor = datetime.fromisoformat(previous.created_at) if previous else instant
            at = resolve_invitation_time(str(item.value["at"]), anchor)
            expires = resolve_invitation_time(str(item.value["expires"]), anchor)
            rows.append(
                FactRow(
                    "invitations",
                    {
                        "invitation_id": identity,
                        "tenant_id": tenant,
                        "email": item.value["email"],
                        "role": item.value["role"],
                        "token_hash": token_hashes[(item.kind, item.key)],
                        "created_by": "operator",
                        "created_at": at,
                        "expires_at": expires,
                    },
                )
            )
    return StoreBatch(rows, entries)
