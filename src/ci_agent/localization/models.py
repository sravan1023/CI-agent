"""Ranked suspects and their report-scoped evidence references."""

from typing import Literal

from pydantic import BaseModel, Field

ContextKind = Literal["failure", "test", "requirement", "source", "diff", "configuration"]


class EvidenceReference(BaseModel):
    id: str
    source: Literal["log", "report", "git"]
    location: str
    revision: str | None = None
    base: str | None = None
    path: str | None = None
    start_line: int | None = None
    end_line: int | None = None


class Contribution(BaseModel):
    signal: str
    points: int
    reason: str
    evidence_ids: list[str]


class Suspect(BaseModel):
    path: str
    score: int
    start_line: int | None = None
    end_line: int | None = None
    contributions: list[Contribution]


class ContextItem(BaseModel):
    evidence_id: str
    kind: ContextKind
    text: str


class ContextBundle(BaseModel):
    items: list[ContextItem] = Field(default_factory=list)
    omitted_items: int = 0
    truncated_items: int = 0


class FailureLocalization(BaseModel):
    failure_id: str
    status: Literal["ranked", "no_candidates", "revision_conflict", "revision_unavailable"]
    suspects: list[Suspect] = Field(default_factory=list)
    evidence: list[EvidenceReference] = Field(default_factory=list)
    context: ContextBundle = Field(default_factory=ContextBundle)
    diagnostics: list[str] = Field(default_factory=list)


class Localization(BaseModel):
    schema_version: Literal[1] = 1
    revision: str | None
    comparison_base: str | None
    exploratory: bool
    failures: list[FailureLocalization]
    omitted_failures: int = 0
