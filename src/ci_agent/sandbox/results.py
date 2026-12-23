"""Container observations kept separate from investigation decisions."""

from typing import Literal

from pydantic import Field

from ci_agent.investigation.models import StrictRecord


class TestObservation(StrictRecord):
    node_id: str
    stage: Literal["setup", "call", "teardown", "collection"]
    outcome: Literal["passed", "failed", "skipped"]
    reason: str | None = None


class FailureMatch(StrictRecord):
    node_id: str | None = None
    stage: str | None = None
    signature: str


class ExperimentResult(StrictRecord):
    version: Literal[1] = 1
    action_id: str
    invocation: int
    revision: str
    profile_id: str
    image_id: str
    role: str
    hunk_id: str | None = None
    status: Literal["passed", "failed", "blocked", "timed_out", "interrupted"]
    duration_seconds: float
    exit_code: int | None = None
    selected: list[str] = Field(default_factory=list)
    collected: list[str] = Field(default_factory=list)
    started: list[str] = Field(default_factory=list)
    observations: list[TestObservation] = Field(default_factory=list)
    failure_signatures: list[str] = Field(default_factory=list)
    failure_matches: list[FailureMatch] = Field(default_factory=list)
    tool_findings: list[str] = Field(default_factory=list)
    snapshot_digest: str | None = None
    test_sources: dict[str, str] = Field(default_factory=dict)
    omitted_files: int = 0
    output_truncated: bool = False
    prerequisite_failure: bool = False
    cleanup_complete: bool = True
    log_excerpt: str = ""
    diagnostic: str | None = None
