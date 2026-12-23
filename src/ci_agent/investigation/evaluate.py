"""Evaluate the observed controls for each original failure."""

import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from ci_agent.investigation.case import (
    ConfirmedCause, FailureDecision, FailureSubject, HypothesisAssessment, InvestigationReport, RepeatSummary, RunEvidence,
)
from ci_agent.investigation.plan_state import InvestigationRecord
from ci_agent.sandbox.actions import HunkReference, TestInvocation
from ci_agent.sandbox.results import ExperimentResult
from ci_agent.sandbox.runner import IMAGE_ID, _validate_plan
from ci_agent.sandbox.snapshot import SnapshotError, selectors

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class Trial:
    action: TestInvocation
    result: ExperimentResult
    outcome: str

    @property
    def id(self) -> str:
        return f"run-{self.result.invocation}"

    @property
    def environment(self) -> tuple[str, str, str]:
        return self.result.revision, self.result.profile_id, self.result.image_id

    @property
    def fixed_input(self) -> tuple:
        return self.environment, self.result.snapshot_digest, tuple(self.result.selected), self.result.hunk_id


def _observe(subject: FailureSubject, action: TestInvocation, result: ExperimentResult) -> str:
    target = subject.test_id
    if (
        result.invocation < 1 or result.revision != action.revision or result.profile_id != action.profile_id
        or result.role != action.role or result.hunk_id != action.hunk_id or result.selected != selectors(action)
        or not IMAGE_ID.fullmatch(result.image_id) or not result.cleanup_complete
    ):
        return "unusable"
    if result.status in {"timed_out", "interrupted"}:
        return result.status
    events = [event for event in result.observations if event.node_id == target]
    if any(event.outcome == "skipped" for event in events):
        return "skipped"
    if not target or target not in result.started or result.started != result.collected:
        return "unusable"
    if action.selection.kind in {"test", "ordered"} and result.started != result.selected:
        return "unusable"
    failed = [event.stage for event in events if event.outcome == "failed"]
    if result.status == "failed" and result.exit_code == 1 and failed:
        if any(
            match.node_id == target and match.stage in failed and match.signature == subject.signature
            for match in result.failure_matches
        ) and subject.signature in result.failure_signatures:
            return "original_failure"
        return "different_failure" if result.failure_signatures and subject.signature not in result.failure_signatures else "unusable"
    if (
        not failed and result.exit_code in {0, 1}
        and any(event.stage == "call" and event.outcome == "passed" for event in events)
    ):
        if result.status == "passed" and result.exit_code == 0 and all(
            event.outcome == "passed" for event in result.observations
        ):
            return "passed"
        if result.status == "failed" and action.selection.kind in {"file", "suite"}:
            return "target_passed_in_group"
    return "unusable"


def _subjects(record: InvestigationRecord) -> list[FailureSubject]:
    if record.case is not None:
        return record.case.failures
    # Older dry-run checkpoints still expose the failures represented by their comparisons.
    actions = {action.id: action for action in record.plan.actions}
    found = {}
    for comparison in record.plan.comparisons:
        control = actions.get(comparison.control_id)
        test = control.selection.node_id if control and control.selection.kind == "test" else None
        found.setdefault(comparison.failure_id, FailureSubject(
            id=comparison.failure_id, signature=comparison.expected_failure_signature, test_id=test,
        ))
    return list(found.values())


def _tests_unchanged(hunk: HunkReference, node: str) -> bool:
    path = PurePosixPath(hunk.path)
    return (
        hunk.path != node.partition("::")[0] and path.name != "conftest.py"
        and not path.name.startswith("test_") and not path.name.endswith("_test.py")
        and not any(component in {"tests", "test"} for component in path.parts[:-1])
    )


def _proof_inputs(control: Trial, trial: Trial, restored: Trial | None, hunk: HunkReference, node: str) -> bool:
    expected = [node]
    path = node.partition("::")[0]
    left, right = control.result, trial.result
    digest = left.test_sources.get(path, "")
    if (
        not _tests_unchanged(hunk, node) or control.environment != trial.environment or left.revision != hunk.revision
        or left.hunk_id is not None or right.hunk_id != hunk.id
        or control.action.role != "baseline" or trial.action.role != "hunk_reversal"
        or left.selected != expected or right.selected != expected or left.omitted_files != right.omitted_files
        or not _DIGEST.fullmatch(digest) or right.test_sources.get(path) != digest
        or not all(_DIGEST.fullmatch(value or "") for value in (left.snapshot_digest, right.snapshot_digest))
        or left.snapshot_digest == right.snapshot_digest or left.invocation >= right.invocation
    ):
        return False
    if restored is None:
        return True
    third = restored.result
    return (
        restored.action.role == "restored_baseline" and restored.environment == control.environment
        and third.hunk_id is None and third.selected == expected and third.omitted_files == left.omitted_files
        and third.test_sources.get(path) == digest and third.snapshot_digest == left.snapshot_digest
        and right.invocation < third.invocation
    )


def _same_location(hypothesis, hunk: HunkReference) -> bool:
    location = hypothesis.location
    return (
        location is not None and location.path == hunk.path and location.start_line is not None
        and location.start_line <= hunk.new_start + max(1, hunk.new_count) - 1
        and (location.end_line or location.start_line) >= hunk.new_start
    )


def _repeat_summary(trials: list[Trial]) -> RepeatSummary:
    outcomes = [trial.outcome for trial in trials]
    return RepeatSummary(
        matching_failures=outcomes.count("original_failure"), passes=outcomes.count("passed"),
        different_failures=outcomes.count("different_failure"), skipped=outcomes.count("skipped"),
        timed_out=outcomes.count("timed_out"), other_unusable=outcomes.count("unusable") + outcomes.count("interrupted"),
    )


def _subject_decision(
    subject: FailureSubject, record: InvestigationRecord, *, stop: str | None, prerequisite: bool,
) -> FailureDecision:
    plan = record.plan
    action_by_id = {action.id: action for action in plan.actions}
    hunk_by_id = {hunk.id: hunk for hunk in plan.hunks}
    comparisons = [item for item in plan.comparisons if item.failure_id == subject.id]
    action_ids = {
        identity for comparison in comparisons
        for identity in (comparison.control_id, comparison.trial_id, comparison.restored_control_id) if identity
    }
    latest = {}
    trials = []
    seen = set()
    for result in sorted(record.results, key=lambda item: item.invocation):
        if result.action_id not in action_ids or result.action_id not in action_by_id or result.invocation in seen:
            continue
        seen.add(result.invocation)
        action = action_by_id[result.action_id]
        item = Trial(action, result, _observe(subject, action, result))
        trials.append(item)
        latest[action.id] = item

    evidence = [
        RunEvidence(
            id=trial.id, action_id=trial.action.id, invocation=trial.result.invocation, role=trial.action.role,
            outcome=trial.outcome, revision=trial.result.revision, profile_id=trial.result.profile_id,
            image_id=trial.result.image_id, hunk_id=trial.result.hunk_id, detail=trial.result.diagnostic,
        )
        for trial in trials
    ]
    notes = []
    assessments = {
        item.id: HypothesisAssessment(
            hypothesis_id=item.id, mechanism=item.mechanism, reason="Comparable evidence has not resolved this hypothesis.",
            supporting_evidence_ids=item.supporting_evidence_ids, conflicting_evidence_ids=item.conflicting_evidence_ids,
        )
        for item in subject.hypotheses
    }
    baseline = next((
        trial for trial in trials if trial.action.role in {"baseline", "repeat"}
        and _DIGEST.fullmatch(trial.result.snapshot_digest or "")
    ), None)
    repeats = None
    mixed = False
    contradictory_baseline = False
    fixed = [
        trial for trial in trials if baseline and trial.fixed_input == baseline.fixed_input
        and trial.action.role in {"baseline", "repeat", "restored_baseline"}
    ]
    if len(fixed) > 1 or any(item.factor == "repetition" for item in comparisons):
        repeats = _repeat_summary(fixed)
        mixed = repeats.matching_failures > 0 and repeats.passes > 0
        contradictory_baseline = bool(repeats.different_failures)
        if mixed:
            total = repeats.matching_failures + repeats.passes + repeats.different_failures
            notes.append(f"Suspected flakiness under fixed conditions. The original failure matched {repeats.matching_failures} of {total} valid attempts.")
        if contradictory_baseline:
            notes.append("A different failure signature occurred under the same baseline conditions.")

    proved = []
    next_check = None
    for comparison in comparisons:
        control, trial = latest.get(comparison.control_id), latest.get(comparison.trial_id)
        if comparison.expected_failure_signature != subject.signature:
            notes.append("An experiment comparison names a different original failure signature.")
            continue
        if comparison.factor == "revision" and control and trial and control.outcome == "original_failure" and trial.outcome == "passed":
            if control.result.image_id == trial.result.image_id and control.result.profile_id == trial.result.profile_id:
                notes.append(f"The comparison revision passed in {trial.id}. This narrows the regression window.")
        elif comparison.factor in {"order", "test_scope"} and control and trial and control.outcome == "passed":
            if (
                trial.outcome == "original_failure" and control.environment == trial.environment
                and control.result.snapshot_digest and control.result.snapshot_digest == trial.result.snapshot_digest
            ):
                notes.append(f"The outcome depends on test order or scope in {control.id} and {trial.id}. The state mechanism remains unresolved.")
                next_check = "Repeat with the proposed predecessor in the same process, then isolate which state it changes."
        elif comparison.factor in {"settings", "runtime", "dependencies"} and control and trial:
            if (
                control.outcome == "original_failure" and trial.outcome == "passed"
                and control.result.revision == trial.result.revision and control.result.selected == trial.result.selected
                and control.result.snapshot_digest and control.result.snapshot_digest == trial.result.snapshot_digest
                and (comparison.factor != "settings" or control.result.image_id == trial.result.image_id)
            ):
                notes.append(f"The same test passed after changing the approved {comparison.factor} profile in {trial.id}.")
                next_check = "Restore the original runner profile and check that the same failure returns."
        if comparison.factor != "hunk" or not subject.test_id or not control or not trial:
            continue
        hunk = hunk_by_id.get(trial.result.hunk_id)
        restored = latest.get(comparison.restored_control_id)
        if (
            hunk is None or control.result.revision != plan.investigated_revision
            or not _proof_inputs(control, trial, restored, hunk, subject.test_id)
        ):
            notes.append("The isolated reversal did not preserve the required test, source snapshot, runner, or action order.")
            continue
        if control.outcome != "original_failure":
            notes.append("The original failure signature was not reproduced on the baseline.")
            continue
        candidates = [
            item for item in subject.hypotheses if comparison.hypothesis_ids
            and item.id == comparison.hypothesis_ids[0] and _same_location(item, hunk)
        ]
        baseline_conflicts = [
            item for item in trials if item.fixed_input == control.fixed_input
            and item.outcome in {"passed", "different_failure"}
        ]
        if trial.outcome == "original_failure" and not baseline_conflicts:
            for hypothesis in candidates:
                assessments[hypothesis.id] = assessments[hypothesis.id].model_copy(update={
                    "state": "contradicted", "reason": "The original failure persisted after the isolated reversal.",
                    "evidence_ids": [control.id, trial.id],
                })
        if trial.outcome != "passed":
            notes.append(f"The reversed trial did not pass the original test in {trial.id}.")
            continue
        if restored is None or restored.outcome != "original_failure":
            notes.append("The restored baseline has no comparable observation of the original failure signature.")
            next_check = "Run the restored baseline with the same test and runner."
            if comparison.restored_control_id in record.progress.pending:
                next_check += f" The pending action is {comparison.restored_control_id}."
            continue
        trial_conflicts = [
            item for item in trials if item.fixed_input == trial.fixed_input
            and item.outcome in {"original_failure", "different_failure"}
        ]
        if baseline_conflicts or trial_conflicts:
            notes.append("Comparable reruns contradict the reversal sequence.")
            continue
        proved.append((hunk, [control.id, trial.id, restored.id], candidates))

    cause = None
    if len({item[0].id for item in proved}) == 1:
        hunk, run_ids, candidates = proved[0]
        start = max(1, hunk.new_start)
        cause = ConfirmedCause(
            path=hunk.path, start_line=start, end_line=start + max(1, hunk.new_count) - 1,
            hunk_id=hunk.id, revision=hunk.revision, evidence_ids=run_ids,
            statement="Reversing this captured change made the same test pass. Restoring the original source reproduced its failure.",
        )
        for hypothesis in candidates:
            assessments[hypothesis.id] = assessments[hypothesis.id].model_copy(update={
                "state": "supported", "reason": "The hypothesis location matches the demonstrated source change.", "evidence_ids": run_ids,
            })
            for alternative in subject.hypotheses:
                if (
                    alternative.id not in {item.id for item in candidates}
                    and alternative.prediction.condition == hypothesis.prediction.condition
                    and alternative.prediction.falsifying_observation == hypothesis.prediction.expected_observation
                ):
                    assessments[alternative.id] = assessments[alternative.id].model_copy(update={
                        "state": "contradicted", "reason": "The same controlled comparison produced this alternative's stated falsifier.",
                        "evidence_ids": run_ids,
                    })
    elif proved:
        notes.append("Several isolated changes produced valid reversal sequences. The evidence does not isolate a single cause.")

    if cause:
        diagnosis, reason = "confirmed", cause.statement
        next_check = None
    elif any(trial.result.prerequisite_failure for trial in trials):
        diagnosis = "blocked"
        reason = next((
            trial.result.diagnostic for trial in trials if trial.result.prerequisite_failure and trial.result.diagnostic
        ), "The required test runner could not initialize.")
    elif prerequisite and (action_ids or not plan.investigated_revision or plan.status == "blocked"):
        diagnosis, reason = "blocked", stop or "The required revision, plan, or runner is unavailable."
    else:
        diagnosis = "inconclusive"
        reason = notes[-1] if notes else "No approved experiment resolved this original failure."
        if record.progress.invocations_remaining and record.progress.seconds_remaining:
            if mixed:
                next_check = "Repeat the exact failing test with its revision, image, profile, and source held fixed."
            elif not next_check:
                next_check = "Reproduce the same test failure and obtain a comparison that changes one factor."
        else:
            reason += " The diagnosis budget is exhausted."
            next_check = None
    return FailureDecision(
        failure_id=subject.id, test_id=subject.test_id, signature=subject.signature, diagnosis=diagnosis,
        reason=reason, cause=cause, suspects=subject.suspects, source_evidence=subject.evidence,
        hypothesis_assessments=list(assessments.values()), evidence=evidence, observations=notes,
        repeats=repeats, next_experiment=next_check,
    )


def evaluate(
    record: InvestigationRecord, *, stop_reason: str | None = None, prerequisite_failure: bool = False,
) -> InvestigationReport:
    plan, progress = record.plan, record.progress
    if plan.status == "ready":
        try:
            _validate_plan(plan)
            if record.case and record.case.revision != plan.investigated_revision:
                raise SnapshotError("The captured failure revision conflicts with the saved plan.")
        except SnapshotError as error:
            stop_reason = str(error)
            prerequisite_failure = True
            record = record._replace(results=[])
    else:
        exhausted = not plan.budgets.diagnosis.invocations or not plan.budgets.diagnosis.elapsed_seconds
        prerequisite_failure = not exhausted
        stop_reason = stop_reason or next(iter(plan.diagnostics), None)
    stop = stop_reason or progress.stop_reason
    return InvestigationReport(
        investigation_id=plan.id, job=record.case.job if record.case else None, revision=plan.investigated_revision,
        invocations_used=progress.invocations_used, invocations_remaining=progress.invocations_remaining,
        seconds_remaining=progress.seconds_remaining, refinements_remaining=progress.refinements_remaining,
        stop_reason=stop, prerequisite_failure=prerequisite_failure,
        failures=[
            _subject_decision(subject, record, stop=stop, prerequisite=prerequisite_failure)
            for subject in _subjects(record)
        ],
    )
