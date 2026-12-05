"""A batch's isolated git and metadata participants."""

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

from blizzard_mock.forge.domain.git import GitTransactionFactory, ISeedGitBackend
from blizzard_mock.forge.domain.levers import ILeverStore, LeverTransactionFactory
from blizzard_mock.forge.domain.state import IWriteForgeState, StateTransactionFactory


@dataclass
class ForgeTransaction:
    git: ISeedGitBackend
    state: IWriteForgeState
    levers: ILeverStore
    dirty: bool = True


class ForgeTransactionUnit:
    """Stage a request and publish it as one coordinated unit."""

    def __init__(
        self, git: GitTransactionFactory, state: StateTransactionFactory, levers: LeverTransactionFactory
    ) -> None:
        self._git = git
        self._state = state
        self._levers = levers

    @contextmanager
    def transaction(self, repos: Sequence[tuple[str, str]], *, check: bool = False) -> Generator[ForgeTransaction]:
        git = self._git.begin(repos)
        try:
            state = self._state.begin()
            levers = self._levers.begin()
            transaction = ForgeTransaction(git.git, state.state, levers.levers)
            yield transaction
            if not check and transaction.dirty:
                try:
                    git.publish()
                    state.publish()
                    levers.publish()
                except BaseException:
                    levers.rollback()
                    state.rollback()
                    git.rollback()
                    raise
        finally:
            git.close()
