"""Fixture-owned mirrors of the version 3 configuration document entries."""

from typing import Any, Literal

from pydantic import Field, PrivateAttr

from ..enums import LandingPolicy
from .shared import Model


class Forge(Model):
    slug: str
    name: str | None = None
    kind: str
    api_base: str
    web_base: str | None = None


class Credential(Model):
    slug: str
    name: str | None = None
    forge: str
    binding: str
    secret: str
    settings: dict[str, Any] = Field(default_factory=dict)


class WorkSource(Model):
    slug: str
    name: str | None = None
    provider: str
    locator: str
    forge: str
    annotate: bool = False
    credential: str | None = None


class Repository(Model):
    slug: str
    name: str | None = None
    forge: str
    owner: str
    repo: str
    base_branch: str
    credential: str
    landing_policy: LandingPolicy | None = None
    allow_no_ci: bool = False
    park_timeout_hours: int | None = None


class Project(Model):
    slug: str
    name: str | None = None
    description: str = ""
    color: str | None = None
    sources: list[str] = Field(default_factory=list[str])
    repositories: list[str] = Field(default_factory=list[str])
    landing_order: list[str] | None = None
    repository_branches: dict[str, str] | None = None


class UrgencyIcon(Model):
    media_type: str
    data: str


class Urgency(Model):
    slug: str
    name: str | None = None
    color: str | None = None
    emoji: str | None = None
    icon: UrgencyIcon | None = None


class Settings(Model):
    default_urgency: str | None = None
    #: The name of the graph work ingested without one lands on.
    default_graph: str | None = None


class Scope(Model):
    slug: str
    description: str = ""
    project: str | None = None


class Routine(Model):
    _synthetic_slug: bool = PrivateAttr(default=False)
    slug: str | None = None
    name: str | None = None
    graph_name: str
    default_scope_slug: str
    default_model: list[str] = Field(default_factory=list[str])
    default_effort: str | None = None
    default_harnesses: list[str] = Field(default_factory=list[str])
    default_urgency: str | None = None
    scopes: list[str] = Field(default_factory=list[str])
    project: str | None = None

    def mark_synthetic_slug(self) -> None:
        self._synthetic_slug = True

    def has_synthetic_slug(self) -> bool:
        return self._synthetic_slug


class CadenceSchedule(Model):
    cron: str | None = None
    zone: str | None = None


class Chore(Model):
    key: str
    routine: str
    scopes: Literal["all"] | list[str] | None = None
    mode: Literal["full", "delta"] | None = None
    note: str | None = None
    promote: bool | None = None
    urgency: str | None = None


class Cadence(Model):
    slug: str
    name: str | None = None
    schedule: CadenceSchedule | None = None
    spacing: str | None = None
    anchor: Literal["scheduled", "started", "finished"] | None = None
    chores: list[Chore] = Field(default_factory=list[Chore])
    project: str | None = None
