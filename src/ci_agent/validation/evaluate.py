"""Judge paired observations independently of the diagnosis and patch provider."""

from ci_agent.sandbox.results import ExperimentResult
from ci_agent.validation.models import CheckStatus, ValidationCheck, ValidationFinding, ValidationReport


def check_status(result: ExperimentResult) -> CheckStatus:
    if result.status in {"timed_out", "interrupted"}:
        return result.status
    if result.output_truncated or not result.cleanup_complete:
        return "unavailable"
    if result.status in {"passed", "failed"}:
        return result.status
    if result.started and any(event.outcome == "skipped" for event in result.observations):
        return "skipped"
    return "unavailable"


def _findings(check: ValidationCheck) -> dict[tuple, ValidationFinding]:
    result = check.observation
    if check.status != "failed" or result is None:
        return {}
    items = {}
    failed_events = {(event.node_id, event.stage) for event in result.observations if event.outcome == "failed"}
    collection_failed = any(stage == "collection" for _, stage in failed_events)
    for match in result.failure_matches:
        if (match.node_id, match.stage) not in failed_events and not (collection_failed and match.stage == "collection"):
            continue
        node = match.node_id or "pytest collection"
        items[node, match.stage, match.signature] = ValidationFinding(
            check=check.kind, subject=node, stage=match.stage, signature=match.signature,
        )
    for finding in result.tool_findings:
        items[finding, None, finding] = ValidationFinding(
            check=check.kind, subject=check.source_path or "source", signature=finding,
        )
    return items


def _observed_tests(check: ValidationCheck) -> set[str]:
    result = check.observation
    if result is None or not result.started or result.started != result.collected:
        return set()
    ended, incomplete = set(), set()
    matched = {(match.node_id, match.stage) for match in result.failure_matches}
    for event in result.observations:
        if event.outcome == "skipped" or (event.outcome == "failed" and (event.node_id, event.stage) not in matched):
            incomplete.add(event.node_id)
        if event.stage == "call" or event.outcome == "failed":
            ended.add(event.node_id)
    return (set(result.started) & ended) - incomplete


def _test_evidence_complete(check: ValidationCheck) -> bool:
    observed = _observed_tests(check)
    return bool(observed) and len(observed) == len(check.observation.started)


def _pair_has_new_failures(before: ValidationCheck, after: ValidationCheck) -> list[ValidationFinding]:
    if before.status not in {"passed", "failed", "skipped"} or after.status != "failed":
        return []
    baseline = _findings(before)
    patched = _findings(after)
    if before.selection is not None:
        patched_nodes = _observed_tests(after)
        compared = _observed_tests(before) & patched_nodes
        complete_baseline = _test_evidence_complete(before)
        new_nodes = patched_nodes - set(before.observation.collected) if complete_baseline else set()
        comparable = compared | new_nodes
        return [finding for key, finding in patched.items() if key not in baseline and (
            finding.subject in comparable or (complete_baseline and finding.stage == "collection")
        )]
    return [finding for key, finding in patched.items() if key not in baseline]


def _pair_coverage_complete(before: ValidationCheck, after: ValidationCheck) -> bool:
    if before.selection is None:
        return before.status in {"passed", "failed"}
    return (
        _test_evidence_complete(before) and _test_evidence_complete(after)
        and before.observation.started == after.observation.started
    )


def decide(report: ValidationReport) -> None:
    """Finalize the verdict from checks already durably associated with this run."""
    baseline = {check.kind: check for check in report.checks if check.side == "baseline"}
    candidate = {check.kind: check for check in report.checks if check.side == "candidate"}
    original = (report.target, report.original_signature)
    report.status, report.target_recovered = "unverified", None

    def has_original(check: ValidationCheck) -> bool:
        return any((finding.subject, finding.signature) == original for finding in _findings(check).values())

    report.baseline_reproduced = "target" in baseline and has_original(baseline["target"])
    report.notes = [
        f"The original failure reproduced in isolation and had a different outcome in the baseline {kind} check."
        for kind, check in baseline.items()
        if kind in {"related", "suite"} and report.baseline_reproduced and _test_evidence_complete(check) and not has_original(check)
    ]
    patched_target = candidate.get("target")
    if patched_target and patched_target.status in {"passed", "failed"} and _test_evidence_complete(patched_target):
        report.target_recovered = patched_target.status == "passed"

    report.preexisting_failures = [finding for check in baseline.values() for finding in _findings(check).values()]
    report.regressions = [
        finding for kind, before in baseline.items() if kind in candidate
        for finding in _pair_has_new_failures(before, candidate[kind])
    ]
    report.finished = True
    persisting = next((check.kind for check in candidate.values() if has_original(check)), None)
    if report.baseline_reproduced and persisting:
        report.status, report.reason = "failed", f"The candidate reproduced the original failure in the {persisting} check."
    elif report.regressions:
        first = report.regressions[0]
        report.status, report.reason = "failed", f"The {first.check} check found a new failure at {first.subject}."
    elif report.stop_reason:
        report.reason = report.stop_reason
    elif not report.baseline_reproduced:
        report.reason = "The clean baseline did not reproduce the original target failure."
    elif not all(check.status == "passed" for check in candidate.values()):
        remaining = next(check for check in candidate.values() if check.status != "passed")
        report.reason = (
            f"The {remaining.kind} check still has a pre-existing failure."
            if remaining.status == "failed" and set(_findings(remaining)) & set(_findings(baseline[remaining.kind]))
            else f"The candidate {remaining.kind} check was {remaining.status.replace('_', ' ')}."
        )
    elif not all(_pair_coverage_complete(before, candidate[kind]) for kind, before in baseline.items()):
        report.reason = "The paired checks did not preserve complete, comparable coverage."
    elif report.target_recovered and set(baseline) == set(candidate) == {"target", "related", "suite", "lint", "typecheck"}:
        report.status, report.reason = "verified", "The original target recovered and all five paired checks passed with full coverage."
    else:
        report.reason = "The validation run lacks complete evidence for the required checks."
