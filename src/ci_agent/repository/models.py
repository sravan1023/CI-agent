"""Versioned repository context attached to a local analysis."""

from typing import Literal

from pydantic import BaseModel, Field


class RunFact(BaseModel):
    kind: Literal["tested_revision", "pr_base", "python", "platform", "variable"]
    value: str
    line: int


class RevisionBinding(BaseModel):
    selected: str | None = None
    selection: Literal["explicit", "log", "head"] | None = None
    observed: list[RunFact] = Field(default_factory=list)
    status: Literal["matched", "explicit", "unbound", "conflict", "unavailable"] = "unavailable"


class Comparison(BaseModel):
    parents: list[str] = Field(default_factory=list)
    pr_base: str | None = None
    pr_base_evidence: list[RunFact] = Field(default_factory=list)
    base: str | None = None
    selection: Literal["explicit", "pr_base", "first_parent"] | None = None


class PathMapping(BaseModel):
    failure_id: str
    kind: Literal["test", "frame", "collection"]
    observed_path: str
    observed_line: int | None = None
    evidence_location: str | None = None
    path: str | None = None
    match: Literal["exact", "suffix"] | None = None
    issue: str | None = None


class Excerpt(BaseModel):
    path: str
    revision: str
    kind: Literal["test", "source", "requirement", "manifest", "workflow"]
    start_line: int
    end_line: int
    text: str


class PythonLink(BaseModel):
    failure_id: str
    importer: str
    import_line: int
    target: str
    call_line: int | None = None
    symbol: str | None = None
    start_line: int | None = None
    end_line: int | None = None


class Hunk(BaseModel):
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[str]


class Change(BaseModel):
    path: str
    status: Literal["added", "deleted", "modified", "type_changed"]
    before_mode: str | None
    after_mode: str | None
    before_blob: str | None = None
    after_blob: str | None = None
    hunks: list[Hunk] = Field(default_factory=list)
    issue: str | None = None


class Declaration(BaseModel):
    kind: Literal["python", "python_constraint", "runner", "variable"]
    value: str
    path: str
    line: int
    scope: str | None = None


class Environment(BaseModel):
    observed: list[RunFact] = Field(default_factory=list)
    declared: list[Declaration] = Field(default_factory=list)
    differences: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class RepositoryContext(BaseModel):
    schema_version: Literal[1] = 1
    revision: RevisionBinding = Field(default_factory=RevisionBinding)
    comparison: Comparison = Field(default_factory=Comparison)
    mappings: list[PathMapping] = Field(default_factory=list)
    changes: list[Change] = Field(default_factory=list)
    excerpts: list[Excerpt] = Field(default_factory=list)
    python_links: list[PythonLink] = Field(default_factory=list)
    environment: Environment = Field(default_factory=Environment)
    diagnostics: list[str] = Field(default_factory=list)
