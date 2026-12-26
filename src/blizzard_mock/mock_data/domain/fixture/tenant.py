"""Select the tenant a fixture application targets, and what a tenant not yet created would hold."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from .application import ApplicationRefusal, Intention
from .shell import ShellSnapshot


class TenantRefusal(ApplicationRefusal):
    """The named tenant cannot be told apart from another open tenant."""


@dataclass(frozen=True)
class TenantRecord:
    tenant_id: str
    name: str


class LedgerRow(Protocol):
    """The part of a ledger row tenant selection reads."""

    @property
    def kind(self) -> str: ...
    @property
    def key(self) -> str: ...
    @property
    def state(self) -> str: ...
    @property
    def minted_id(self) -> str | None: ...


@dataclass(frozen=True)
class TenantSelection:
    """The target tenant: the env's first, a named existing one, or a named one still to be created.

    ``tenant_id`` is ``None`` only for ``create``.
    """

    name: str | None
    tenant_id: str | None
    action: Literal["first", "unchanged", "adopt", "create"]

    @property
    def owes_row(self) -> bool:
        """Whether the ledger must record the tenant: it was just created or adopted by name."""
        return self.name is not None and self.action in {"create", "adopt"}

    def intention(self) -> Intention | None:
        if self.name is None or self.action == "first":
            return None
        return Intention("tenant", self.name, self.action)


def select_tenant(
    name: str | None,
    first: TenantRecord,
    open_tenants: Sequence[TenantRecord],
    ledger: Iterable[LedgerRow],
) -> TenantSelection:
    """Resolve the target from the ledger's tenant rows, then by name, then as a tenant to create.

    ``first`` is the env's first tenant, used when no name is given; a finished ``tenant`` row in ``ledger`` maps a
    tenant name to the id it minted. A recorded id that is no longer open is ignored and the name resolved again.
    """
    if name is None:
        return TenantSelection(None, first.tenant_id, "first")
    recorded = {
        row.key: row.minted_id
        for row in ledger
        if row.kind == "tenant" and row.state == "done" and row.minted_id is not None
    }
    open_ids = {tenant.tenant_id for tenant in open_tenants}
    minted = recorded.get(name)
    if minted is not None and minted in open_ids:
        return TenantSelection(name, minted, "unchanged")
    named = [tenant.tenant_id for tenant in open_tenants if tenant.name == name]
    if len(named) > 1:
        raise TenantRefusal(f"tenant name {name} is held by {len(named)} open tenants: {', '.join(named)}")
    if named:
        return TenantSelection(name, named[0], "adopt")
    return TenantSelection(name, None, "create")


def absent_tenant_snapshot() -> ShellSnapshot:
    """What every new tenant is created holding: the ``default`` project, the ``standard`` urgency at the head of the
    order and named the default, the packaged triage graph's name ``default`` as the default graph, and the built-in
    ``hub`` source."""
    config: dict[str, object] = {
        "version": 3,
        "projects": [{"slug": "default", "name": "Default", "description": "", "sources": [], "repositories": []}],
        "urgencies": [{"slug": "standard", "name": "standard"}],
        "urgency_order": ["standard"],
        "settings": {"default_urgency": "standard", "default_graph": "default"},
        "forges": [],
        "credentials": [],
        "work_sources": [],
        "repositories": [],
    }
    return ShellSnapshot(
        config,
        frozenset(),
        frozenset(),
        frozenset(),
        builtin_sources=frozenset({"hub"}),
    )
