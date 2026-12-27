"""GitHub payload projections and operator enrollment policy."""

from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ci_agent.investigation.models import StrictRecord
from ci_agent.redaction import clean
from ci_agent.sandbox.actions import Commit

Number = Annotated[int, Field(gt=0, le=2**63 - 1)]
Slug = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,100}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")]
Image = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]


class RepositoryPolicy(StrictRecord):
    repository_id: Number
    installation_id: Number
    full_name: Slug
    workflow_ids: Annotated[list[Number], Field(min_length=1, max_length=64)]
    checkout: Path | None = None
    approved_revisions: Annotated[list[Commit], Field(max_length=1000)] = Field(default_factory=list)
    image: Image | None = None
    openai_model: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,100}$")] | None = None
    publish: bool = False

    @field_validator("checkout")
    @classmethod
    def absolute_checkout(cls, path: Path | None) -> Path | None:
        if path is not None and not path.is_absolute():
            raise ValueError("The managed checkout must use an absolute path.")
        return path


class GitHubPolicy(StrictRecord):
    app_id: Number
    bot_user_id: Number | None = None
    repositories: Annotated[list[RepositoryPolicy], Field(min_length=1, max_length=100)]

    @model_validator(mode="after")
    def unique_repositories(self):
        if len({item.repository_id for item in self.repositories}) != len(self.repositories):
            raise ValueError("Each GitHub repository may be enrolled once.")
        return self

    def enrollment(self, repository_id: int, installation_id: int, workflow_id: int) -> RepositoryPolicy | None:
        return next((item for item in self.repositories if (
            item.repository_id == repository_id and item.installation_id == installation_id and workflow_id in item.workflow_ids
        )), None)


class Payload(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class Identity(Payload):
    id: Number


class Ref(Payload):
    sha: Commit
    repo: Identity | None = None


class PullRequest(Payload):
    number: Number
    head: Ref
    base: Ref


class WorkflowRun(Payload):
    id: Number
    workflow_id: Number
    run_attempt: Number
    status: str
    conclusion: str | None
    event: str | None = None
    head_sha: Commit | None = None
    head_branch: Annotated[str, StringConstraints(max_length=512)] | None = None
    head_repository: Identity | None = None
    repository: Identity | None = None
    pull_requests: Annotated[list[PullRequest], Field(max_length=100)] = Field(default_factory=list)

    @field_validator("head_branch")
    @classmethod
    def redact_branch(cls, value: str | None) -> str | None:
        return " ".join(clean(value).split()) if value is not None else None


class Delivery(Payload):
    action: str
    installation: Identity
    repository: Identity
    workflow_run: WorkflowRun


class Step(Payload):
    number: Number
    name: Annotated[str, StringConstraints(max_length=512)]
    conclusion: Annotated[str, StringConstraints(max_length=64)] | None = None

    @field_validator("name", "conclusion")
    @classmethod
    def redact(cls, value: str | None) -> str | None:
        return " ".join(clean(value).split()) if value is not None else None


class Job(Payload):
    id: Number
    run_id: Number
    run_attempt: Number | None = None
    head_sha: Commit | None = None
    status: str
    conclusion: str | None
    name: Annotated[str, StringConstraints(max_length=512)]
    steps: Annotated[list[Step], Field(max_length=256)] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def redact(cls, value: str) -> str:
        return " ".join(clean(value).split())


class RunKey(StrictRecord):
    repository_id: Number
    installation_id: Number
    workflow_id: Number
    run_id: Number
    attempt: Number


class JobInput(StrictRecord):
    run: WorkflowRun
    job: Job


class JobReport(StrictRecord):
    repository_id: Number
    repository: Slug
    run_id: Number
    attempt: Number
    job_id: Number
    job_name: str
    branch: str | None = None
    tested_sha: Commit | None = None
    head_sha: Commit | None = None
    revision_kind: Literal["head", "merge", "unresolved"] = "unresolved"
    approved: bool = False
    completeness: Literal["complete", "partial"] = "partial"
    pull_request: Number | None = None
    log_available: bool = False
    junit_available: bool = False
    steps: list[Step] = Field(default_factory=list)
    diagnostics: list[str] = Field(default_factory=list)
    analysis: dict | None = None
    investigation: dict | None = None
    preview: str = ""
