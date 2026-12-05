"""Lookup and bind fixture keys within a repository."""

from typing import Protocol


class IReadSeedKeys(Protocol):
    def get_seed_number(self, repo: str, key: str) -> int | None: ...


class IWriteSeedKeys(IReadSeedKeys, Protocol):
    def put_seed_number(self, repo: str, key: str, number: int) -> None: ...
