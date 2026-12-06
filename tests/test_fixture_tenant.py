"""Selecting the tenant a fixture application targets."""

import pytest

from blizzard_mock.mock_data.domain.fixture.application import Intention
from blizzard_mock.mock_data.domain.fixture.tenant import TenantRecord, TenantRefusal, TenantSelection, select_tenant

_FIRST = TenantRecord("t_first", "default")
_OPEN = [_FIRST, TenantRecord("t_work", "work")]


def test_no_name_selects_first_tenant_without_intention() -> None:
    selection = select_tenant(None, _FIRST, _OPEN, {"work": "t_work"})

    assert selection == TenantSelection(None, "t_first", "first")
    assert selection.intention() is None


def test_recorded_open_tenant_is_unchanged_even_when_renamed() -> None:
    selection = select_tenant("work", _FIRST, [_FIRST, TenantRecord("t_minted", "renamed")], {"work": "t_minted"})

    assert selection == TenantSelection("work", "t_minted", "unchanged")
    assert selection.intention() == Intention("tenant", "work", "unchanged")


def test_stale_record_falls_back_to_adopting_by_name() -> None:
    selection = select_tenant("work", _FIRST, _OPEN, {"work": "t_closed"})

    assert selection == TenantSelection("work", "t_work", "adopt")
    assert selection.intention() == Intention("tenant", "work", "adopt")


def test_stale_record_without_named_tenant_creates() -> None:
    selection = select_tenant("fresh", _FIRST, _OPEN, {"fresh": "t_closed"})

    assert selection == TenantSelection("fresh", None, "create")
    assert selection.intention() == Intention("tenant", "fresh", "create")


def test_unrecorded_name_adopts_open_tenant() -> None:
    assert select_tenant("work", _FIRST, _OPEN, {}) == TenantSelection("work", "t_work", "adopt")


def test_unknown_name_creates() -> None:
    assert select_tenant("fresh", _FIRST, _OPEN, {}) == TenantSelection("fresh", None, "create")


def test_ambiguous_name_is_refused_naming_both_ids() -> None:
    tenants = [_FIRST, TenantRecord("t_a", "work"), TenantRecord("t_b", "work")]

    with pytest.raises(TenantRefusal, match=r"t_a, t_b"):
        select_tenant("work", _FIRST, tenants, {})
