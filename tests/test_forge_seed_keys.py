"""Seed key lookup belongs to the per-repository metadata store."""

from blizzard_mock.forge.internal.state_store import InMemoryForgeState


def test_seed_numbers_are_scoped_to_repository() -> None:
    state = InMemoryForgeState()
    assert state.get_seed_number("one/repo", "first") is None
    state.put_seed_number("one/repo", "first", 1)
    state.put_seed_number("two/repo", "first", 3)
    assert state.get_seed_number("one/repo", "first") == 1
    assert state.get_seed_number("two/repo", "first") == 3
    assert state.get_seed_number("one/repo", "other") is None
