"""What a removed tree held and whose it was; written before the removal ("Protected data and removal records (0.25.0)")."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RepositoryHead(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    commit: str | None = Field(description="None for a repository without a commit")
    remotes: list[str] = Field(default_factory=list, description="without user names, passwords or query strings")
    unreadable: str | None = Field(default=None, description="why Git could not read it, for example a broken worktree link")


class TreeContents(BaseModel):
    """`files_list` is a gzip file of JSON lines: path, size and write time of every file."""

    model_config = ConfigDict(frozen=True)

    files_list: str
    files: int = Field(ge=0)
    bytes: int = Field(ge=0)
    repositories: list[RepositoryHead] = Field(default_factory=list)


class TreeJob(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    who: str
    what: str
    last_event: str
    result: str | None = None


class TreeRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    contents: TreeContents
    owners: list[str]
    jobs: list[TreeJob]
