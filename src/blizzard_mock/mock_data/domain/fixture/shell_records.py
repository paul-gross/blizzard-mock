"""The shell's store contribution: people and invitations as rows, ledger reservations, and entropy needs."""

from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime

from ..facts import FactRow
from .application import Intention
from .persistence import EntropyNeed, LedgerEntry, StoreBatch, StoreInputs
from .time import resolve_fixture_instant


def _work(
    intentions: Sequence[Intention],
    tenant: str,
    ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
) -> Iterator[tuple[Intention, LedgerEntry | None]]:
    for item in intentions:
        repair = item.kind == "person" and item.action == "unchanged" and item.context.get("membership_missing")
        if (item.kind not in ShellRecords.kinds or item.action in {"unchanged", "unreconciled"}) and not repair:
            continue
        previous = ledger.get((tenant, item.kind, item.key, "hub"))
        if item.action == "create" and previous is not None and previous.state == "done":
            previous = None
        yield item, previous


class ShellRecords:
    kinds = frozenset({"person", "invitation"})

    def entropy(
        self,
        intentions: Sequence[Intention],
        tenant: str,
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
    ) -> tuple[EntropyNeed, ...]:
        needs: list[EntropyNeed] = []
        for item, previous in _work(intentions, tenant, ledger):
            needs_id = not item.context.get("id") and not (previous and previous.minted_id)
            token = item.kind == "invitation" and item.action == "create"
            if needs_id or token:
                needs.append(
                    EntropyNeed(
                        item.kind, item.key, ("usr" if item.kind == "person" else "inv") if needs_id else "", token
                    )
                )
        return tuple(needs)

    def compose(
        self,
        intentions: Sequence[Intention],
        ledger: Mapping[tuple[str, str, str, str], LedgerEntry],
        inputs: StoreInputs,
    ) -> StoreBatch:
        instant = inputs.instant
        timestamp = instant.isoformat()
        rows: list[FactRow] = []
        entries: list[LedgerEntry] = []
        for item, previous in _work(intentions, inputs.tenant, ledger):
            identity = str(
                item.context.get("id")
                or (previous.minted_id if previous else "")
                or inputs.identities[(item.kind, item.key)]
            )
            entries.append(
                LedgerEntry(
                    inputs.tenant,
                    item.kind,
                    item.key,
                    "hub",
                    identity,
                    None,
                    "pending",
                    previous.created_at if previous else timestamp,
                )
            )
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
                                "tenant_id": inputs.tenant,
                                "user_id": identity,
                                "role": item.value["role"],
                                "set_at": instant,
                                "set_by": "operator",
                            },
                        )
                    )
            elif item.action == "create":
                anchor = datetime.fromisoformat(previous.created_at) if previous else instant
                rows.append(
                    FactRow(
                        "invitations",
                        {
                            "invitation_id": identity,
                            "tenant_id": inputs.tenant,
                            "email": item.value["email"],
                            "role": item.value["role"],
                            "token_hash": inputs.token_hashes[(item.kind, item.key)],
                            "created_by": "operator",
                            "created_at": resolve_fixture_instant(str(item.value["at"]), anchor),
                            "expires_at": resolve_fixture_instant(str(item.value["expires"]), anchor),
                        },
                    )
                )
        return StoreBatch(rows, entries)
