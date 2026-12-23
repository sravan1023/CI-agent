"""Generate and admit a candidate against a current confirmed diagnosis."""

import hashlib
import json
import os
from collections.abc import Mapping
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal
from uuid import uuid4

from ci_agent.ai.provider import ProviderError, unique_json_fields
from ci_agent.investigation.case import FailureDecision, InvestigationReport
from ci_agent.investigation.evaluate import evaluate
from ci_agent.investigation.hypotheses import repository_allowed
from ci_agent.investigation.plan_state import CheckpointError, InvestigationRecord, PlanStore
from ci_agent.investigation.planner import stable_id
from ci_agent.patches.diff import EditScope, PatchPolicyError, allowed_source, apply_candidate
from ci_agent.patches.models import DraftPatch, PatchCandidate, PatchReport, PatchRequest
from ci_agent.patches.provider import OpenAIPatchProvider, ScriptedPatchProvider
from ci_agent.redaction import clean
from ci_agent.repository.git_objects import GitError, GitObjects
from ci_agent.sandbox.snapshot import SnapshotError, reverse_recorded_hunk
from ci_agent.validation.models import ValidationReport

ProviderName = Literal["scripted", "openai"]


def _plain(value: str) -> str:
    return " ".join(clean(value).split())


def confirmed_decision(record: InvestigationRecord, failure_id: str | None) -> FailureDecision:
    if record.assessment is None:
        raise PatchPolicyError("Save an investigation verdict before generating a candidate.")
    if failure_id is None:
        eligible = [item for item in record.assessment.failures if item.diagnosis == "confirmed" and item.cause]
        if len(eligible) > 1:
            raise PatchPolicyError("Select one confirmed failure with --failure.")
        if not eligible:
            raise PatchPolicyError("The investigation has no confirmed source diagnosis.")
        selected = eligible[0]
    else:
        selected = next((item for item in record.assessment.failures if item.failure_id == failure_id), None)
        if selected is None or selected.diagnosis != "confirmed" or selected.cause is None:
            raise PatchPolicyError("The selected failure has no confirmed source diagnosis.")
    current = next((item for item in evaluate(record).failures if item.failure_id == selected.failure_id), None)
    if current is None or current.diagnosis != "confirmed" or current.cause != selected.cause:
        raise PatchPolicyError("The saved diagnosis is stale or lacks its verified controls.")
    test_path = (selected.test_id or "").partition("::")[0]
    if not allowed_source(selected.cause.path) or selected.cause.path.casefold() == test_path.casefold():
        raise PatchPolicyError("The confirmed change is outside the supported Python source files. Review it manually.")
    return selected


def _excerpt(source: bytes, start: int, count: int) -> str:
    try:
        text = source.decode("utf-8")
    except UnicodeDecodeError:
        raise PatchPolicyError("The candidate source must be UTF-8.") from None
    region = "\n".join(text.split("\n")[start - 1 : start - 1 + count])
    if "\0" in text or "PRIVATE KEY-----" in region or len(region) > 4800:
        raise PatchPolicyError("The confirmed source excerpt exceeds the safe input bounds.")
    return clean(region)


def confirmed_source(
    record: InvestigationRecord, decision: FailureDecision, repo: Path,
) -> tuple[bytes, bytes, str, EditScope]:
    cause = decision.cause
    hunk = next((item for item in record.plan.hunks if item.id == cause.hunk_id), None)
    if hunk is None or hunk.path != cause.path or hunk.revision != cause.revision or not cause.evidence_ids:
        raise PatchPolicyError("The confirmed source change could not be bound to its recorded Git hunk.")
    git = GitObjects(repo)
    entry = git.tree(cause.revision).get(cause.path)
    if entry is None or not entry.is_file or entry.oid != hunk.new_blob:
        raise PatchPolicyError("The approved source blob is unavailable at the confirmed revision.")
    original = git.blob(entry)
    restored = reverse_recorded_hunk(git, hunk, original)
    editable, insertions = set(), set()
    for tag, start, end, _, _ in SequenceMatcher(
        None, original.split(b"\n"), restored.split(b"\n"), autojunk=False,
    ).get_opcodes():
        if tag == "equal":
            continue
        if start < cause.start_line - 1 or end > cause.end_line:
            raise PatchPolicyError("The verified reversal does not match the confirmed line range.")
        editable.update(range(start + 1, end + 1))
        insertions.update(range(start, end + 1))
    if not insertions:
        raise PatchPolicyError("The verified reversal does not identify editable source lines.")
    return original, restored, entry.oid, EditScope(frozenset(editable), frozenset(insertions))


def _prepare(
    record: InvestigationRecord, decision: FailureDecision, repo: Path,
) -> tuple[PatchRequest, bytes, str]:
    cause = decision.cause
    original, restored, base_blob, scope = confirmed_source(record, decision, repo)
    excerpt_start = max(1, cause.start_line - 4)
    count = cause.end_line - excerpt_start + 5
    if count > 80:
        raise PatchPolicyError("The confirmed region needs a wider source review than this planner supports.")
    supported = [item for item in decision.hypothesis_assessments if item.state == "supported" and item.mechanism]
    expected = "Restore the behavior that passed the original failing test in the isolated reversal."
    return PatchRequest(
        request_id=uuid4().hex, failure_id=decision.failure_id, base_revision=cause.revision,
        path=cause.path, start_line=cause.start_line, end_line=cause.end_line, excerpt_start=excerpt_start,
        editable_lines=sorted(scope.lines), insertion_after=sorted(scope.after),
        source=_excerpt(original, excerpt_start, count), verified_restoration=_excerpt(restored, excerpt_start, count),
        mechanism=_plain(supported[0].mechanism if supported else cause.statement),
        expected_behavior=expected, evidence_ids=cause.evidence_ids,
    ), original, base_blob


def _decode(payload: str, request: PatchRequest) -> DraftPatch:
    if not isinstance(payload, str) or len(payload) > 32000:
        raise PatchPolicyError("The provider returned an oversized draft.")
    try:
        draft = DraftPatch.model_validate(json.loads(payload, object_pairs_hook=unique_json_fields))
    except (ValueError, RecursionError):
        raise PatchPolicyError("The provider returned an invalid patch draft.") from None
    if draft.request_id != request.request_id or draft.base_revision != request.base_revision:
        raise PatchPolicyError("The draft refers to a stale revision or a different request.")
    if draft.diff is not None and (
        not draft.evidence_ids or len(draft.evidence_ids) != len(set(draft.evidence_ids))
        or not set(draft.evidence_ids) <= set(request.evidence_ids)
    ):
        raise PatchPolicyError("The draft must cite distinct evidence from the confirmed cause.")
    return draft


def propose_patch(
    store: PlanStore, repo: Path, failure_id: str | None = None, *, provider_name: ProviderName = "scripted",
    model: str | None = None, settings: Mapping[str, str] | None = None,
) -> PatchReport:
    record = store.investigation()
    investigation_id = record.plan.id

    def outcome(status, reason, candidate=None) -> PatchReport:
        return PatchReport(
            investigation_id=investigation_id, failure_id=failure_id, status=status, reason=_plain(reason),
            candidate=candidate,
        )

    try:
        decision = confirmed_decision(record, failure_id)
    except PatchPolicyError as error:
        return outcome("ineligible", str(error))
    failure_id = decision.failure_id
    try:
        request, original, base_blob = _prepare(record, decision, repo)
    except (PatchPolicyError, GitError, SnapshotError) as error:
        return outcome("blocked", str(error))
    existing = next((item for item in reversed(store.candidates(record.evidence_revision)) if item.failure_id == failure_id), None)
    if existing is not None:
        # Reopening the candidate still verifies the private artifact before offering it for validation.
        try:
            candidate, _ = store.load_candidate_patch(existing.id)
        except CheckpointError as error:
            return outcome("blocked", str(error))
        return outcome("candidate", "Reused the approved candidate for this evidence.", candidate)
    try:
        if provider_name == "scripted":
            provider = ScriptedPatchProvider()
        elif provider_name == "openai":
            env = os.environ if settings is None else settings
            if not repository_allowed(repo.resolve(), env.get("CI_AGENT_REMOTE_REPOS", "")):
                return outcome("blocked", "Remote inference is disabled for this repository by local policy.")
            provider = OpenAIPatchProvider(env.get("OPENAI_API_KEY", ""), model or "")
        else:
            return outcome("blocked", "Unknown candidate patch provider.")
        remaining = store.reserve_patch_request(record.evidence_revision, failure_id)
        response = provider.generate(request, min(12.0, remaining))
    except ProviderError as error:
        return outcome("abstained" if error.refused else "blocked", str(error))
    except (OSError, CheckpointError) as error:
        return outcome("blocked", str(error))
    try:
        draft = _decode(response.payload, request)
        if draft.diff is None:
            return outcome("abstained", draft.rationale)
        patch = draft.diff.encode("utf-8")
        scope = EditScope(frozenset(request.editable_lines), frozenset(request.insertion_after))
        application = apply_candidate(original, patch, request.path, scope)
    except (PatchPolicyError, UnicodeError) as error:
        return outcome("rejected", str(error) if isinstance(error, PatchPolicyError) else "The diff contains invalid text.")
    digest = hashlib.sha256(patch).hexdigest()
    candidate = PatchCandidate(
        id=stable_id("candidate", {
            "investigation": investigation_id, "failure": failure_id,
            "evidence_revision": record.evidence_revision, "digest": digest,
        }),
        investigation_id=investigation_id, failure_id=failure_id, base_revision=request.base_revision,
        base_blob=base_blob, path=request.path, hunk_id=decision.cause.hunk_id, patch_digest=digest,
        added_lines=application.added, removed_lines=application.removed,
        rationale=_plain(draft.rationale), expected_behavior=request.expected_behavior,
        evidence_ids=draft.evidence_ids, display_diff=clean(draft.diff),
        provider=provider_name, model=_plain(response.model),
    )
    try:
        store.save_candidate(record.evidence_revision, candidate, patch)
        candidate, _ = store.load_candidate_patch(candidate.id)
    except CheckpointError as error:
        return outcome("blocked", str(error))
    return outcome("candidate", "The exact diff applies to the committed source and awaits independent validation.", candidate)


def with_candidate_reviews(
    report: InvestigationReport, candidates: list[PatchCandidate], validations: list[ValidationReport],
) -> InvestigationReport:
    by_failure = {item.failure_id: item for item in candidates}
    verdict = {item.candidate_id: item.status for item in validations if item.finished}
    failures = [
        item.model_copy(update={
            "fix_status": verdict.get(by_failure[item.failure_id].id, "candidate"),
            "candidate": by_failure[item.failure_id],
        })
        if item.diagnosis == "confirmed" and item.failure_id in by_failure else item
        for item in report.failures
    ]
    return report.model_copy(update={"failures": failures, "validations": validations})
