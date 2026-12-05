"""In-memory lever store (``ILeverStore``).

Holds the active *state* levers, keyed by ``(kind, scope)``. Action levers are
never stored — they fire and mutate git/thread state at arm time. Process-local,
same lifetime as the forge process.
"""

from __future__ import annotations

from copy import deepcopy

from blizzard_mock.forge.domain.levers import Lever, LeverKind


class InMemoryLeverStore:
    """Process-local active-lever set. Implements ``ILeverStore``."""

    def __init__(self) -> None:
        self._levers: dict[tuple[LeverKind, str], Lever] = {}

    def fork(self) -> InMemoryLeverStore:
        staged = InMemoryLeverStore()
        staged._levers = deepcopy(self._levers)
        return staged

    def publish(self, staged: InMemoryLeverStore) -> None:
        self._levers = staged._levers

    def begin(self) -> _LeverTransaction:
        return _LeverTransaction(self)

    def arm(self, lever: Lever) -> None:
        self._levers[lever.kind, lever.scope_key()] = lever

    def clear(
        self,
        kind: LeverKind,
        repo: str | None,
        number: int | None,
        branch: str | None = None,
        pattern: str | None = None,
    ) -> None:
        scope = Lever(kind=kind, repo=repo, number=number, branch=branch, pattern=pattern).scope_key()
        for key in list(self._levers):
            if key[0] is kind and (key[1] == scope or key[1].startswith(scope + "!")):
                self._levers.pop(key)

    def clear_all(self) -> None:
        self._levers.clear()

    def active(self) -> list[Lever]:
        return list(self._levers.values())

    def find(self, kind: LeverKind, repo: str | None, number: int | None) -> Lever | None:
        for lever in self._levers.values():
            if lever.kind is kind and lever.matches(repo, number):
                return lever
        return None

    def consume(self, lever: Lever) -> None:
        if lever.remaining is None:
            return
        lever.remaining -= 1
        if lever.remaining <= 0:
            self._levers.pop((lever.kind, lever.scope_key()), None)


class _LeverTransaction:
    def __init__(self, store: InMemoryLeverStore) -> None:
        self._store = store
        self._before = store.fork()
        self.levers = store.fork()

    def publish(self) -> None:
        self._store.publish(self.levers)

    def rollback(self) -> None:
        self._store.publish(self._before)
