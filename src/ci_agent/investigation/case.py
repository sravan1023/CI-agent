"""Persisted investigation inputs and evidence-based verdicts."""

from typing import Literal

from pydantic import Field

from ci_agent.investigation.models import Hypothesis, StrictRecord
from ci_agent.localization.models import EvidenceReference
from ci_agent.patches.models import PatchCandidate
from ci_agent.validation.models import ValidationReport


class FailureSubject(StrictRecord):
    id: str
    signature: str
    test_id: str | None
    category: str = "unknown"
    suspects: list[str] = Field(default_factory=list)
    evidence: list[EvidenceReference] = Field(default_factory=list)
    hypotheses: list[Hypothesis] = Field(default_factory=list)


class CaseSummary(StrictRecord):
    job: str | None = None
    revision: str | None = None
    failures: list[FailureSubject]


class RunEvidence(StrictRecord):
    id: str
    action_id: str
    invocation: int
    role: str
    outcome: str
    revision: str
    profile_id: str
    image_id: str
    hunk_id: str | None = None
    detail: str | None = None


class HypothesisAssessment(StrictRecord):
    hypothesis_id: str
    mechanism: str | None = None
    state: Literal["supported", "contradicted", "unresolved"] = "unresolved"
    reason: str
    evidence_ids: list[str] = Field(default_factory=list)
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    conflicting_evidence_ids: list[str] = Field(default_factory=list)


class ConfirmedCause(StrictRecord):
    path: str
    start_line: int
    end_line: int
    hunk_id: str
    revision: str
    statement: str
    evidence_ids: list[str]


class RepeatSummary(StrictRecord):
    matching_failures: int = 0
    passes: int = 0
    different_failures: int = 0
    skipped: int = 0
    timed_out: int = 0
    other_unusable: int = 0


class FailureDecision(StrictRecord):
    failure_id: str
    test_id: str | None
    signature: str
    diagnosis: Literal["confirmed", "inconclusive", "blocked"]
    fix_status: Literal["none", "candidate", "verified", "failed", "unverified"] = "none"
    candidate: PatchCandidate | None = None
    reason: str
    cause: ConfirmedCause | None = None
    suspects: list[str] = Field(default_factory=list)
    source_evidence: list[EvidenceReference] = Field(default_factory=list)
    hypothesis_assessments: list[HypothesisAssessment] = Field(default_factory=list)
    evidence: list[RunEvidence] = Field(default_factory=list)
    observations: list[str] = Field(default_factory=list)
    repeats: RepeatSummary | None = None
    next_experiment: str | None = None


class InvestigationReport(StrictRecord):
    schema_version: Literal[1] = 1
    investigation_id: str
    job: str | None
    revision: str | None
    invocations_used: int
    invocations_remaining: int
    seconds_remaining: int
    refinements_remaining: int
    stop_reason: str | None = None
    prerequisite_failure: bool = False
    failures: list[FailureDecision]
    validations: list[ValidationReport] = Field(default_factory=list)
