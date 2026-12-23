"""Combine saved evidence into a versioned analysis record."""

import hashlib
import json
from pathlib import Path

from ci_agent.localization.ranking import localize
from ci_agent.models import Analysis, FailureRecord, Observation
from ci_agent.parsers.common import Finding, comparable_node, log_line
from ci_agent.parsers.junit import ReportResult, parse_report
from ci_agent.parsers.pytest_log import parse_log
from ci_agent.repository.context import repository_context
from ci_agent.triage import classify

MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_REPORT_BYTES = 8 * 1024 * 1024
MAX_LINE_CHARS = 32 * 1024


class InputError(ValueError):
    """The required input cannot be analyzed."""


def _read(path: Path, limit: int) -> tuple[bytes, bool]:
    if not path.is_file():
        raise OSError("Expected a file.")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    return data[:limit], len(data) > limit


def _message(value: str | None) -> str | None:
    if value is None:
        return None
    # Preserve whitespace inside assertion values and parameter IDs.
    return log_line(value).strip()


def _same_case(local: Finding, report: Finding) -> bool:
    if report.test_id and local.test_id:
        return comparable_node(local.test_id) == comparable_node(report.test_id)
    if local.test_id and report.suite and report.case_name:
        node = comparable_node(local.test_id)
        path, _, selector = node.partition("::")
        *classes, name = selector.split("::")
        module_and_class = ".".join([path.removesuffix(".py").replace("/", "."), *classes])
        return name == report.case_name and (
            report.suite == module_and_class or report.suite.endswith("." + module_and_class)
        )
    return (
        local.stage == "collection" and local.case_name is not None
        and local.case_name == report.case_name
    )


def _signature_fields(finding: Finding) -> tuple:
    node = comparable_node(finding.test_id) if finding.test_id else None
    return (
        node,
        None if node else finding.case_name,
        None if node or finding.stage in {"setup", "call", "teardown"} else finding.step,
        finding.stage,
        finding.exception,
        _message(finding.message),
    )


def _report_matches(observed: Finding, report: Finding) -> bool:
    if observed.identity_is_redacted or report.identity_is_redacted:
        return False
    if report.stage and observed.stage != report.stage:
        return False
    if observed.exception and report.exception and observed.exception != report.exception:
        return False
    return observed.message is not None and _message(observed.message) == _message(report.message)


def _merge_report(findings: list[Finding], report: ReportResult, diagnostics: list[str]) -> None:
    log_findings = tuple(findings)
    for entry in report.findings:
        candidates = [finding for finding in log_findings if _same_case(finding, entry)]
        matches = [finding for finding in candidates if _report_matches(finding, entry)]
        if len(matches) == 1:
            match = matches[0]
            match.evidence.extend(entry.evidence)
            match.assertion = match.assertion or entry.assertion
        else:
            if candidates:
                diagnostics.append("Log and JUnit failure details conflict or cannot be matched to one observation.")
                if len(candidates) == 1:
                    entry.test_id = entry.test_id or candidates[0].test_id
            findings.append(entry)
    if any(_same_case(failure, case) for case in report.other_cases for failure in log_findings):
        diagnostics.append("A passing or skipped JUnit case has a failure in the log. Both outcomes were observed.")
        for case in report.other_cases:
            matches = [failure for failure in log_findings if _same_case(failure, case)]
            if len(matches) == 1:
                matches[0].evidence.extend(case.evidence)


def _failure_records(findings: list[Finding]) -> list[FailureRecord]:
    records: list[FailureRecord] = []
    by_signature: dict[str, FailureRecord] = {}
    for finding in findings:
        fields = _signature_fields(finding)
        digest = hashlib.sha256(json.dumps(fields, ensure_ascii=True).encode()).hexdigest()
        signature = f"v1:{digest}"
        observation = Observation(
            step=finding.step, session=finding.session, evidence=finding.evidence, frames=finding.frames,
        )
        if not finding.identity_is_redacted and signature in by_signature:
            existing = by_signature[signature]
            existing.observations.append(observation)
            existing.assertion = existing.assertion or finding.assertion
            continue
        category = classify(finding.stage, finding.exception, finding.message, finding.test_id)
        missing = [key for key in ("stage", "exception", "message") if getattr(finding, key) is None]
        if finding.test_id is None and category == "test":
            missing.append("test_id")
        record = FailureRecord(
            id=f"failure-{len(records) + 1}", signature=signature, category=category,
            test_id=finding.test_id, case_name=finding.case_name, stage=finding.stage, exception=finding.exception,
            message=finding.message, assertion=finding.assertion, observations=[observation], missing=missing,
        )
        records.append(record)
        if not finding.identity_is_redacted:
            by_signature[signature] = record
    return records


def analyze(
    log: Path, report: Path | None = None, *, repo: Path | None = None,
    revision: str | None = None, base: str | None = None,
) -> Analysis:
    """Analyze a required saved log and an optional JUnit report."""
    if repo is None and (revision is not None or base is not None):
        raise InputError("A repository is required when selecting revisions.")
    try:
        data, truncated = _read(log, MAX_LOG_BYTES)
    except OSError:
        raise InputError("Could not read the required log file.") from None

    report_data = None
    report_issue = None
    if report is not None:
        try:
            report_data, oversized = _read(report, MAX_REPORT_BYTES)
            if oversized:
                report_data, report_issue = None, "JUnit report exceeded the input limit."
        except OSError:
            report_issue = "Could not read the optional JUnit report."
    return analyze_evidence(data, report_data, repo=repo, revision=revision, base=base, truncated=truncated, report_issue=report_issue)


def analyze_evidence(
    data: bytes, report_data: bytes | None = None, *, repo: Path | None = None, revision: str | None = None,
    base: str | None = None, truncated: bool = False, report_issue: str | None = None,
) -> Analysis:
    """Analyze bounded evidence without writing raw inputs to disk."""
    if repo is None and (revision is not None or base is not None):
        raise InputError("A repository is required when selecting revisions.")
    diagnostics = []
    truncated = truncated or len(data) > MAX_LOG_BYTES
    data = data[:MAX_LOG_BYTES]
    if truncated:
        diagnostics.append("Log exceeded the input limit. Only its initial portion was analyzed.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("utf-8-sig", errors="replace")
        diagnostics.append("Log contained invalid UTF-8.")
    if not text.strip() or "\0" in text:
        raise InputError("The required log must contain readable UTF-8 text.")
    lines = text.split("\n")
    if any(len(line) > MAX_LINE_CHARS for line in lines):
        diagnostics.append("One or more oversized log lines were omitted.")
        text = "\n".join(line if len(line) <= MAX_LINE_CHARS else "" for line in lines)
    parsed = parse_log(text)
    diagnostics.extend(parsed.diagnostics)

    if report_issue is not None:
        diagnostics.append(report_issue)
    if report_data is not None:
        if len(report_data) > MAX_REPORT_BYTES:
            diagnostics.append("JUnit report exceeded the input limit.")
        else:
            result = parse_report(report_data)
            diagnostics.extend(result.diagnostics)
            _merge_report(parsed.findings, result, diagnostics)
            if result.findings:
                parsed.test_outcome = "failed"

    if not parsed.findings and parsed.test_outcome == parsed.job_outcome == "unknown":
        diagnostics.append("Input provided no supported test or job outcome.")
    missing = [key for key, value in (
        ("job", parsed.job), ("job_outcome", parsed.job_outcome), ("test_outcome", parsed.test_outcome),
    ) if value is None or value == "unknown"]
    failures = _failure_records(parsed.findings)
    repository = repository_context(repo, failures, text, parsed.job, revision, base) if repo is not None else None
    localization = localize(failures, repository) if repository is not None else None
    record = Analysis(
        completeness="partial" if diagnostics or (repository and repository.diagnostics) else "complete",
        job=parsed.job, job_outcome=parsed.job_outcome,
        job_evidence=parsed.job_evidence,
        test_outcome=parsed.test_outcome, steps=parsed.steps, failures=failures,
        missing=missing, diagnostics=list(dict.fromkeys(diagnostics)), repository=repository, localization=localization,
    )
    if repo is not None:
        try:
            record._repo_path = repo.resolve()
        except (OSError, RuntimeError):
            pass
    return record
