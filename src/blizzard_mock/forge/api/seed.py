"""Fixture seed control-plane routes."""

import re
from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from blizzard_mock.forge.domain.git import HistoryCommit
from blizzard_mock.forge.domain.seed import CommentSeed, PullSeed, RepositorySeed, SeedItem, TimedSeed, validate_ref
from blizzard_mock.forge.domain.seed_service import SeedService

router = APIRouter(prefix="/_seed", tags=["seed"])


def validate_files(files: dict[str, str]) -> dict[str, str]:
    for name in files:
        path = PurePosixPath(name)
        if (
            not name
            or path.is_absolute()
            or any(part in (".", "..", ".git") for part in name.split("/"))
            or "\\" in name
            or "\0" in name
            or "//" in name
        ):
            raise ValueError("unsafe file path")
    return files


def validate_repo(owner: str, name: str) -> None:
    if (
        not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}", owner)
        or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", name)
        or name in (".", "..")
        or name.lower().endswith(".git")
    ):
        raise ValueError("invalid repository")


class CommitBody(TimedSeed):
    message: str
    author: str
    at: AwareDatetime
    files: dict[str, str]

    _files = field_validator("files")(validate_files)

    def as_history(self) -> HistoryCommit:
        return HistoryCommit(self.message, self.author, self.at.isoformat(), self.files)


class RepositoryBody(BaseModel):
    owner: str = Field(pattern=re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$"))
    name: str = Field(pattern=r"^[A-Za-z0-9._-]{1,100}$")
    default_branch: str
    history: list[CommitBody] = Field(min_length=1)
    check: bool = False
    _branch = field_validator("default_branch")(validate_ref)

    @model_validator(mode="after")
    def valid_repo(self) -> "RepositoryBody":
        validate_repo(self.owner, self.name)
        return self


class BatchBody(BaseModel):
    items: list[Annotated[SeedItem, Field(discriminator="op")]]
    check: bool = False

    @model_validator(mode="after")
    def validate_items(self) -> "BatchBody":
        for item in self.items:
            if not isinstance(item, CommentSeed):
                parts = item.repo.split("/")
                if len(parts) != 2:
                    raise ValueError("invalid repository")
                validate_repo(parts[0], parts[1])
            if isinstance(item, PullSeed):
                validate_ref(item.branch)
                validate_ref(item.base)
                for commit in item.commits:
                    validate_files(commit.files)
        return self


def get_seed_service(request: Request) -> SeedService:
    service: SeedService = request.app.state.seed_service
    return service


@router.post("/reset", status_code=204)
def reset(service: Annotated[SeedService, Depends(get_seed_service)]) -> None:
    service.reset()


@router.post("/repos")
def seed_repo(body: RepositoryBody, service: Annotated[SeedService, Depends(get_seed_service)]) -> JSONResponse:
    seed = RepositorySeed(body.owner, body.name, body.default_branch, tuple(c.as_history() for c in body.history))
    return JSONResponse(status_code=service.repository(seed, check=body.check), content={})


@router.post("/batch")
def seed_batch(body: BatchBody, service: Annotated[SeedService, Depends(get_seed_service)]) -> dict[str, object]:
    return {"results": service.batch(body.items, check=body.check)}
