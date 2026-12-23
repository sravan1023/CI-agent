"""Phase 8 request, proposal, and review records."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from ci_agent.investigation.models import Identifier, ShortText, StrictRecord

DiffText = Annotated[str, StringConstraints(min_length=1, max_length=24000)]


class PatchRequest(StrictRecord):
    request_id: Identifier
    failure_id: Identifier
    base_revision: str
    path: str
    start_line: int
    end_line: int
    editable_lines: list[int]
    insertion_after: list[int]
    excerpt_start: int
    source: str
    verified_restoration: str
    mechanism: str
    expected_behavior: str
    evidence_ids: list[str]


class DraftPatch(StrictRecord):
    request_id: Identifier
    base_revision: str
    diff: DiffText | None
    rationale: ShortText
    evidence_ids: Annotated[list[Identifier], Field(max_length=8)]


class PatchCandidate(StrictRecord):
    schema_version: Literal[1] = 1
    id: str
    investigation_id: str
    failure_id: str
    base_revision: str
    base_blob: str
    path: str
    hunk_id: str
    patch_digest: str
    added_lines: int
    removed_lines: int
    rationale: str
    expected_behavior: str
    evidence_ids: list[str]
    display_diff: str
    provider: Literal["scripted", "openai"]
    model: str


class PatchReport(StrictRecord):
    investigation_id: str
    failure_id: str | None = None
    status: Literal["candidate", "ineligible", "blocked", "rejected", "abstained"]
    reason: str
    candidate: PatchCandidate | None = None
