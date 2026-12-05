"""A batch's isolated git and metadata participants."""

from collections.abc import Callable, Generator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass

from blizzard_mock.forge.domain.git import GitTransactionFactory, ISeedGitBackend
from blizzard_mock.forge.domain.levers import ILeverStore, LeverTransaction, LeverTransactionFactory
from blizzard_mock.forge.domain.state import IWriteForgeState, StateTransaction, StateTransactionFactory


@dataclass
class ForgeTransaction:
    git: ISeedGitBackend
    state: IWriteForgeState
    levers: ILeverStore
    dirty: bool = True


class ForgeTransactionUnit:
    """Stage a request and publish it as one coordinated unit."""

    def __init__(
        self,
        git: GitTransactionFactory,
        state: StateTransactionFactory,
        levers: LeverTransactionFactory,
        metadata_transaction: Callable[[], AbstractContextManager[object]] | None = None,
    ) -> None:
        self._git = git
        self._state = state
        self._levers = levers
        self._metadata_transaction = metadata_transaction

    def metadata_transaction(self) -> AbstractContextManager[object]:
        return self._metadata_transaction() if self._metadata_transaction else nullcontext()

    @contextmanager
    def transaction(self, repos: Sequence[tuple[str, str]], *, check: bool = False) -> Generator[ForgeTransaction]:
        git = self._git.begin(repos)
        try:
            state: StateTransaction | None = None
            levers: LeverTransaction | None = None
            try:
                with self.metadata_transaction():
                    state = self._state.begin()
                    levers = self._levers.begin()
                    transaction = ForgeTransaction(git.git, state.state, levers.levers)
                    yield transaction
                    if check or not transaction.dirty:
                        if self._metadata_transaction:
                            raise _DiscardPreview()
                        return
                    git.publish()
                    state.publish()
                    levers.publish()
            except _DiscardPreview:
                pass
            except BaseException:
                if levers is not None:
                    levers.rollback()
                if state is not None:
                    state.rollback()
                git.rollback()
                raise
        finally:
            git.close()


class _DiscardPreview(Exception):
    pass
