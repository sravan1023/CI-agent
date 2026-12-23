"""Frozen check plans, observations, and candidate verdicts."""

from typing import Literal

from pydantic import Field

from ci_agent.investigation.models import StrictRecord
from ci_agent.sandbox.actions import RunnerProfile, Selection
from ci_agent.sandbox.results import ExperimentResult

CheckKind = Literal["target", "related", "suite", "lint", "typecheck"]
CheckStatus = Literal["never_started", "running", "passed", "failed", "skipped", "unavailable", "timed_out", "interrupted"]
Verdict = Literal["verified", "failed", "unverified"]


class ValidationCheck(StrictRecord):
    kind: CheckKind
    side: Literal["baseline", "candidate"]
    selection: Selection | None = None
    source_path: str | None = None
    status: CheckStatus = "never_started"
    observation: ExperimentResult | None = None
    reason: str | None = None


class ValidationFinding(StrictRecord):
    check: CheckKind
    subject: str
    stage: str | None = None
    signature: str


class ValidationReport(StrictRecord):
    schema_version: Literal[1] = 1
    id: str
    candidate_id: str
    failure_id: str
    base_revision: str
    patch_digest: str
    evidence_revision: int
    image_id: str
    profile: RunnerProfile | None = None
    target: str | None = None
    original_signature: str | None = None
    max_runs: int
    max_seconds: int
    checks: list[ValidationCheck] = Field(default_factory=list)
    status: Verdict = "unverified"
    target_recovered: bool | None = None
    baseline_reproduced: bool = False
    preexisting_failures: list[ValidationFinding] = Field(default_factory=list)
    regressions: list[ValidationFinding] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    reason: str = "Validation is in progress."
    stop_reason: str | None = None
    finished: bool = False
