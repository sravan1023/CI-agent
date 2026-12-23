"""Versioned proposal, experiment, and budget records."""

from typing import Annotated, Literal

from pydantic import Field

from ci_agent.investigation.models import Identifier, Prediction, StrictRecord
from ci_agent.sandbox.actions import Commit, HunkReference, Identity, Name, RunnerProfile, Selector, TestInvocation


class _Proposal(StrictRecord):
    hypothesis_id: Identifier


class RunTest(_Proposal):
    kind: Literal["run_test"]


class RunFile(_Proposal):
    kind: Literal["run_file"]


class RunSuite(_Proposal):
    kind: Literal["run_suite"]


class CompareRevision(_Proposal):
    kind: Literal["compare_revision"]
    revision: Commit


class ReverseHunk(_Proposal):
    kind: Literal["reverse_hunk"]
    hunk_id: Identity


class RepeatTest(_Proposal):
    kind: Literal["repeat_test"]
    runs: Annotated[int, Field(ge=2, le=12)]


class CompareOrder(_Proposal):
    kind: Literal["compare_order"]
    predecessor: Selector


class CompareProfile(_Proposal):
    kind: Literal["compare_profile"]
    profile_id: Name


ExperimentProposal = Annotated[
    RunTest | RunFile | RunSuite | CompareRevision | ReverseHunk | RepeatTest | CompareOrder | CompareProfile,
    Field(discriminator="kind"),
]


class ProposalSet(StrictRecord):
    proposals: Annotated[list[ExperimentProposal], Field(max_length=32)]


class Allowance(StrictRecord):
    invocations: Annotated[int, Field(ge=0, le=200)]
    elapsed_seconds: Annotated[int, Field(ge=0, le=86400)]
    refinements: Annotated[int, Field(ge=0, le=20)]


class ExperimentBudgets(StrictRecord):
    diagnosis: Allowance = Field(default_factory=lambda: Allowance(invocations=12, elapsed_seconds=600, refinements=2))
    patch: Allowance = Field(default_factory=lambda: Allowance(invocations=0, elapsed_seconds=300, refinements=1))
    validation: Allowance = Field(default_factory=lambda: Allowance(invocations=10, elapsed_seconds=600, refinements=0))


class ComparisonPlan(StrictRecord):
    failure_id: Identifier
    expected_failure_signature: Identifier
    hypothesis_ids: list[Identifier]
    predictions: dict[str, Prediction]
    factor: Literal["baseline", "revision", "hunk", "repetition", "order", "runtime", "dependencies", "settings", "test_scope"]
    control_id: Identity
    trial_id: Identity
    restored_control_id: Identity | None = None
    falsifier: str


class ExperimentPlan(StrictRecord):
    schema_version: Literal[1] = 1
    mode: Literal["dry_run"] = "dry_run"
    id: Identity
    status: Literal["ready", "blocked"]
    investigated_revision: Commit | None
    budgets: ExperimentBudgets
    profiles: list[RunnerProfile]
    hunks: list[HunkReference]
    actions: list[TestInvocation]
    comparisons: list[ComparisonPlan]
    diagnostics: list[str]
    stop_conditions: list[str]
