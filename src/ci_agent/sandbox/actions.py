"""Structured test selections, runner profiles, and planned invocations."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from ci_agent.investigation.models import StrictRecord

Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Commit = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Identity = Annotated[str, StringConstraints(pattern=r"^[a-z]+-[0-9a-f]{24}$")]
Selector = Annotated[str, StringConstraints(min_length=1, max_length=600)]


class TestSelection(StrictRecord):
    kind: Literal["test"] = "test"
    node_id: Selector


class FileSelection(StrictRecord):
    kind: Literal["file"] = "file"
    path: Selector


class SuiteSelection(StrictRecord):
    kind: Literal["suite"] = "suite"


class OrderedSelection(StrictRecord):
    kind: Literal["ordered"] = "ordered"
    node_ids: Annotated[list[Selector], Field(min_length=2, max_length=2)]


Selection = Annotated[TestSelection | FileSelection | SuiteSelection | OrderedSelection, Field(discriminator="kind")]


class RunnerProfile(StrictRecord):
    id: Name
    runtime: Name
    dependencies: Name
    settings: Name


DEFAULT_PROFILE = RunnerProfile(
    id="pytest-default", runtime="python", dependencies="project-dependencies", settings="default",
)


class HunkReference(StrictRecord):
    id: Identity
    base: Commit
    revision: Commit
    path: Selector
    old_blob: Commit
    new_blob: Commit
    old_start: Annotated[int, Field(ge=0)]
    old_count: Annotated[int, Field(ge=0)]
    new_start: Annotated[int, Field(ge=0)]
    new_count: Annotated[int, Field(ge=0)]


class TestInvocation(StrictRecord):
    id: Identity
    role: Literal[
        "baseline", "revision_control", "hunk_reversal", "restored_baseline", "repeat",
        "ordered_control", "profile_control", "file_control", "suite_control",
    ]
    ordinal: Annotated[int, Field(ge=1)]
    revision: Commit
    profile_id: Name
    selection: Selection
    hunk_id: Identity | None = None
    timeout_seconds: Annotated[int, Field(ge=1, le=120)]
    expected: Literal["original_failure", "observe", "pass_if_supported", "original_failure_if_supported"]
