"""Shared authoring primitives."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


Key = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
When = str
