"""The full-format world sets every field every fixture model has, so applying it applies the whole format."""

from collections.abc import Iterator
from pathlib import Path
from typing import cast, get_args

from pydantic import BaseModel

from blizzard_mock.mock_data.domain.fixture.models import AnyFixture, ChunkBase
from blizzard_mock.mock_data.internal.fixture_loader import load_fixture

WORLD = Path(__file__).resolve().parent / "support" / "full_format"
VARIABLES = {"BZ_FORGE_PORT": "12345", "BZ_BASE_BRANCH": "main"}
Slot = tuple[str, str]


def slot(model: type[BaseModel], name: str) -> Slot:
    """A field every chunk status shares counts once across them."""
    owner = ChunkBase if issubclass(model, ChunkBase) and name in ChunkBase.model_fields else model
    return owner.__name__, name


def models(annotation: object) -> Iterator[type[BaseModel]]:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
        return
    for part in get_args(annotation):
        yield from models(part)


def declared() -> set[Slot]:
    pending = list(models(AnyFixture))
    seen: set[type[BaseModel]] = set()
    found: set[Slot] = set()
    while pending:
        model = pending.pop()
        if model in seen:
            continue
        seen.add(model)
        for name, field in model.model_fields.items():
            found.add(slot(model, name))
            pending.extend(models(field.annotation))
    return found


def written(value: object) -> Iterator[Slot]:
    if isinstance(value, BaseModel):
        for name in value.model_fields_set:
            yield slot(type(value), name)
            yield from written(getattr(value, name))
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            yield from written(item)


def test_the_full_format_world_leaves_no_field_unset() -> None:
    used = {found for path in sorted(WORLD.glob("*.yaml")) for found in written(load_fixture(path, VARIABLES))}
    assert sorted(declared() - used) == []
