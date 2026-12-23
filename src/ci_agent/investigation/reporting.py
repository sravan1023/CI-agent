"""Human-readable views of the same versioned investigation record."""

import re
from html import escape

from ci_agent.investigation.case import InvestigationReport
from ci_agent.patches.models import PatchCandidate
from ci_agent.validation.models import ValidationReport


def _value(text: str, markdown: bool) -> str:
    safe = " ".join(text.split())
    return re.sub(r"([\\\x60*_{}\[\]()#~!|])", r"\\\1", escape(safe)) if markdown else safe


def candidate_lines(candidate: PatchCandidate, *, markdown: bool = False) -> list[str]:
    lines = [
        f"Candidate {candidate.id} for {_value(candidate.path, markdown)} at {candidate.base_revision}.",
        f"Change size +{candidate.added_lines}/-{candidate.removed_lines}. SHA-256 {candidate.patch_digest}.",
        _value(candidate.rationale, markdown),
        _value(candidate.expected_behavior, markdown),
        "Evidence " + ", ".join(_value(item, markdown) for item in candidate.evidence_ids) + ".",
        "",
    ]
    lines.extend(("    " if markdown else "") + line for line in candidate.display_diff.splitlines())
    return lines


def validation_lines(report: ValidationReport, *, markdown: bool = False) -> list[str]:
    heading = "## " if markdown else ""
    recovered = {True: "yes", False: "no", None: "undetermined"}[report.target_recovered]
    status = report.status if report.finished else "in progress"
    lines = [
        f"{heading}Validation {report.id} for {report.candidate_id}", "",
        f"Verdict {status}. Target recovered {recovered}. "
        f"Original failure reproduced {'yes' if report.baseline_reproduced else 'no'}.",
        _value(report.reason, markdown),
        f"Revision {report.base_revision}. Patch SHA-256 {report.patch_digest}.",
        f"Runner image {report.image_id}. Evidence revision {report.evidence_revision}.", "",
    ]
    for check in report.checks:
        line = f"- {check.side} {check.kind} · {check.status.replace('_', ' ')}"
        if check.observation:
            observation = check.observation
            skipped = len({event.node_id for event in observation.observations if event.outcome == "skipped"})
            line += f" · {observation.duration_seconds:g}s"
            if check.selection:
                line += f" · {len(observation.collected)} collected, {len(observation.started)} started, {skipped} skipped"
        if check.reason:
            line += ". " + _value(check.reason, markdown)
        lines.append(line)
    if report.stop_reason and report.stop_reason != report.reason:
        lines.extend(["", _value(report.stop_reason, markdown)])
    if report.notes:
        lines.extend(["", *(_value(note, markdown) for note in report.notes)])
    for name, findings in (("Baseline failures", report.preexisting_failures), ("New failures", report.regressions)):
        if findings:
            lines.extend(["", name, ""])
            lines.extend(f"- {item.check} · {_value(item.subject, markdown)} · {_value(item.signature, markdown)}" for item in findings)
    return lines


def render_report(report: InvestigationReport, *, markdown: bool = False) -> str:
    def value(text: str) -> str:
        return _value(text, markdown)

    lines = [
        ("# " if markdown else "") + f"Investigation {report.investigation_id}",
        "",
        f"Job {value(report.job or 'unknown')} at revision {report.revision or 'unknown'}.",
        f"Budget used {report.invocations_used} invocations. Remaining {report.invocations_remaining} invocations, "
        f"{report.seconds_remaining}s, and {report.refinements_remaining} refinements.",
    ]
    if report.stop_reason:
        lines.append(value(report.stop_reason))
    if not report.failures:
        lines.extend(["", "There are no captured failures in this checkpoint."])
    for failure in report.failures:
        title = f"{failure.failure_id} - {value(failure.test_id or 'unmapped test')}"
        lines.extend(["", ("## " if markdown else "") + title])
        lines.append(f"Diagnosis **{failure.diagnosis}**, fix **{failure.fix_status}**" if markdown
                     else f"Diagnosis {failure.diagnosis}, fix {failure.fix_status}")
        lines.append(value(failure.reason))
        if failure.suspects:
            lines.append("Suspected locations " + ", ".join(value(path) for path in failure.suspects) + ".")
        if failure.cause:
            cause = failure.cause
            lines.append(f"Confirmed change {value(cause.path)}:{cause.start_line}-{cause.end_line} ({cause.hunk_id}).")
            lines.append("Controls " + ", ".join(cause.evidence_ids) + ".")
        if failure.candidate:
            lines.extend(["", *candidate_lines(failure.candidate, markdown=markdown), ""])
        if failure.repeats:
            counts = failure.repeats
            lines.append(
                f"Fixed conditions yielded {counts.matching_failures} matching failures, {counts.passes} passes, "
                f"{counts.different_failures} different failures, {counts.skipped} skips, "
                f"{counts.timed_out} timeouts, and {counts.other_unusable} other unusable observations."
            )
        for note in failure.observations:
            if note != failure.reason:
                lines.append(value(note))
        if failure.hypothesis_assessments:
            lines.extend(["", "### Hypotheses" if markdown else "Hypotheses", ""])
            for hypothesis in failure.hypothesis_assessments:
                line = f"- {hypothesis.hypothesis_id} {hypothesis.state}. {value(hypothesis.reason)}"
                if hypothesis.evidence_ids:
                    line += " Evidence " + ", ".join(hypothesis.evidence_ids) + "."
                if hypothesis.mechanism:
                    line += " Proposed mechanism. " + value(hypothesis.mechanism)
                lines.append(line)
        if failure.evidence:
            lines.extend(["", "### Recorded runs" if markdown else "Recorded runs", ""])
            for record in failure.evidence:
                line = (
                    f"- {record.id} [{record.action_id}] {record.role.replace('_', ' ')} "
                    f"{record.outcome.replace('_', ' ')} on {record.revision} with {record.profile_id} at {record.image_id}."
                )
                if record.detail:
                    line += " " + value(record.detail)
                lines.append(line)
        if failure.next_experiment:
            lines.extend(["", "Suggested next comparison. " + value(failure.next_experiment)])
    for validation in report.validations:
        lines.extend(["", *validation_lines(validation, markdown=markdown)])
    return "\n".join(lines)
