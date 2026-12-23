"""Records shared by the parsers and the CLI."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr

from ci_agent.investigation.models import HypothesisReport
from ci_agent.localization.models import Localization
from ci_agent.repository.models import RepositoryContext

Category = Literal["test", "collection", "dependency", "configuration", "infrastructure", "unknown"]
Outcome = Literal["passed", "failed", "unknown"]


class Evidence(BaseModel):
    source: Literal["log", "report"]
    location: str
    excerpt: str


class StackFrame(BaseModel):
    path: str
    line: int
    function: str | None = None
    evidence: Evidence


class Observation(BaseModel):
    step: str | None = None
    session: int | None = None
    evidence: list[Evidence] = Field(default_factory=list)
    frames: list[StackFrame] = Field(default_factory=list)


class FailureRecord(BaseModel):
    id: str
    signature: str
    category: Category
    test_id: str | None = None
    case_name: str | None = None
    stage: str | None = None
    exception: str | None = None
    message: str | None = None
    assertion: Evidence | None = None
    observations: list[Observation]
    missing: list[str]
    diagnosis: Literal["pending"] = "pending"


class Step(BaseModel):
    name: str | None = None
    exit_code: int | None = None
    evidence: Evidence
    exit_evidence: Evidence | None = None


class Analysis(BaseModel):
    schema_version: Literal[1] = 1
    completeness: Literal["complete", "partial"]
    job: str | None
    job_outcome: Outcome
    job_evidence: list[Evidence]
    test_outcome: Outcome
    steps: list[Step]
    failures: list[FailureRecord]
    missing: list[str]
    diagnostics: list[str]
    repository: RepositoryContext | None = None
    localization: Localization | None = None
    hypotheses: HypothesisReport | None = None
    _repo_path: Path | None = PrivateAttr(default=None)
