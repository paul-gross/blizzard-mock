"""JSON Schema derived from the authoring models."""

import json
from typing import Any

from pydantic import TypeAdapter

from .models import AnyFixture


def fixture_schema() -> dict[str, Any]:
    return TypeAdapter(AnyFixture).json_schema()


def serialize_schema() -> str:
    return json.dumps(fixture_schema(), indent=2, sort_keys=True) + "\n"
