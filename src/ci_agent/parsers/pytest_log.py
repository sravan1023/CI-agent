"""Read pytest output, including GitHub Actions wrappers."""

import re
from dataclasses import dataclass, field

from ci_agent.models import Evidence, Outcome, StackFrame, Step
from ci_agent.parsers.common import Finding, diagnostic, log_lines, normalize_node, normalize_path
from ci_agent.triage import classify

_SUMMARY = re.compile(r"^(FAILED|ERROR)\s+(.+)$")
_BLOCK = re.compile(r"^_{3,}\s+(.+?)\s+_{3,}$")
_STAGE = re.compile(r"^ERROR at (setup|teardown) of (.+)$")
_TOTAL = re.compile(
    r"^(?:=+\s*)?(?P<counts>\d+ [a-z][\w -]*?(?:,\s*\d+ [a-z][\w -]*?)*)"
    r"\s+in\s+\d+(?:\.\d+)?s(?:\s+=+)?\s*$"
)
_EXIT = re.compile(r"^(?:##\[error\])?Process completed with exit code (-?\d{1,10})\.?$")
_FRAME = re.compile(r"^(?P<path>.+?\.py):(?P<line>\d{1,10})(?::\s*(?:in\s+(?P<function>\S+)|(?P<error>[\w.]+)))?\s*$")
_PYTHON_FRAME = re.compile(r'^File "(?P<path>[^"]+)", line (?P<line>\d{1,10})(?:, in (?P<function>.+))?$')


@dataclass
class LogResult:
    findings: list[Finding] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    job: str | None = None
    job_outcome: Outcome = "unknown"
    job_evidence: list[Evidence] = field(default_factory=list)
    test_outcome: Outcome = "unknown"
    diagnostics: list[str] = field(default_factory=list)


def _split_summary(text: str) -> tuple[str, str | None]:
    # A parameter ID can itself contain the summary delimiter.
    depth = 0
    for index, character in enumerate(text):
        if character == "[":
            depth += 1
        elif character == "]":
            depth = max(0, depth - 1)
        elif depth == 0 and text.startswith(" - ", index):
            return text[:index], text[index + 3 :]
    return text, None


def _name_matches(label: str | None, node: str) -> bool:
    if not label:
        return False
    names = normalize_node(node).split("::")[1:]
    return bool(names) and label in {names[-1], ".".join(names)}


def _new_block(label: str, ref: Evidence, session: int) -> Finding:
    stage = "call"
    if match := _STAGE.fullmatch(label):
        stage, label = match.groups()
    elif label.startswith("ERROR collecting "):
        stage, label = "collection", normalize_path(label.removeprefix("ERROR collecting "))
    return Finding([ref], case_name=label, stage=stage, session=session)


def _end_block(block: Finding | None, blocks: list[Finding]) -> None:
    if block is not None:
        blocks.append(block)


def _attach_detail(summary: Finding, blocks: list[Finding]) -> bool:
    matches = []
    for block in blocks:
        if summary.step_index != block.step_index or summary.session != block.session:
            continue
        if summary.stage != block.stage and not (summary.stage is None and block.stage in {"setup", "teardown"}):
            continue
        if summary.exception and block.exception and summary.exception != block.exception:
            continue
        if summary.test_id and _name_matches(block.case_name, summary.test_id):
            matches.append(block)
        elif summary.stage == "collection" and summary.case_name == block.case_name and block.stage == "collection":
            matches.append(block)
    if len(matches) != 1:
        return False
    block = matches[0]
    summary.case_name = block.case_name
    summary.stage = block.stage
    summary.exception = block.exception or summary.exception
    summary.message = block.message or summary.message
    summary.assertion = block.assertion
    summary.frames = block.frames
    summary.evidence = [*block.evidence, *summary.evidence]
    blocks.remove(block)
    return True


def _summary_key(finding: Finding) -> tuple:
    return (
        finding.test_id, finding.case_name, finding.stage, finding.exception,
        finding.message, finding.step_index, finding.session,
    )


def parse_log(text: str) -> LogResult:
    result = LogResult()
    block = None
    blocks: list[Finding] = []
    summaries: dict[tuple, list[Finding]] = {}
    session = 0
    step = None
    step_index = 0
    terminal_sessions: set[int] = set()
    sessions_with_output: set[int] = set()

    for number, line, _ in log_lines(text):
        if not line:
            continue
        ref = Evidence(source="log", location=f"line {number}", excerpt=line)
        if line.startswith("##[group]Run "):
            _end_block(block, blocks)
            block = None
            step = line.removeprefix("##[group]Run ")
            result.steps.append(Step(name=step, evidence=ref))
            step_index = len(result.steps)
        elif match := _EXIT.fullmatch(line):
            _end_block(block, blocks)
            block = None
            code = int(match[1])
            if step is None:
                result.steps.append(Step(exit_code=code, evidence=ref, exit_evidence=ref))
            else:
                result.steps[-1].exit_code = code
                result.steps[-1].exit_evidence = ref
            if code and not any(f.step_index == step_index for f in (*result.findings, *blocks)):
                result.findings.append(Finding([ref], message=line.removeprefix("##[error]"), step=step, step_index=step_index))
            step = None
            step_index = len(result.steps)
        elif line.startswith(("Job name: ", "Job conclusion: ")):
            result.job_evidence.append(ref)
            label, value = line.split(": ", 1)
            if label == "Job name":
                result.job = value
            elif value.lower() in {"success", "failure"}:
                result.job_outcome = "passed" if value.lower() == "success" else "failed"
        elif re.match(r"^=+\s*test session starts\s*=+$", line):
            _end_block(block, blocks)
            block = None
            session += 1
            sessions_with_output.add(session)
        elif re.match(r"^=+\s+short test summary info\s+=+$", line):
            _end_block(block, blocks)
            block = None
        elif match := _BLOCK.fullmatch(line):
            _end_block(block, blocks)
            block = _new_block(match[1], ref, session)
            block.step, block.step_index = step, step_index
            sessions_with_output.add(session)
        elif match := _TOTAL.fullmatch(line):
            _end_block(block, blocks)
            block = None
            terminal_sessions.add(session)
            counts = match["counts"]
            if re.search(r"\b[1-9]\d* (?:failed|errors?)\b", counts):
                result.test_outcome = "failed"
            elif result.test_outcome == "unknown" and re.search(r"\b[1-9]\d* passed\b", counts):
                result.test_outcome = "passed"
        elif match := _SUMMARY.fullmatch(line):
            node, detail = _split_summary(match[2])
            exception, message = diagnostic(detail)
            is_test = "::" in node
            if not is_test and (match[1] != "ERROR" or not node.endswith(".py")):
                continue
            _end_block(block, blocks)
            block = None
            stage = "call" if match[1] == "FAILED" else None if is_test else "collection"
            finding = Finding(
                [ref], test_id=normalize_node(node) if is_test else None,
                case_name=None if is_test else normalize_path(node), stage=stage,
                exception=exception, message=message, step=step, step_index=step_index, session=session,
            )
            matches = summaries.setdefault(_summary_key(finding), [])
            attached = _attach_detail(finding, blocks)
            if not attached and len(matches) == 1 and not finding.identity_is_redacted:
                matches[0].evidence.append(ref)
            else:
                result.findings.append(finding)
                matches.append(finding)
            sessions_with_output.add(session)
        elif block is not None:
            if match := _FRAME.fullmatch(line) or _PYTHON_FRAME.fullmatch(line):
                block.frames.append(StackFrame(
                    path=normalize_path(match["path"]), line=int(match["line"]), function=match["function"], evidence=ref,
                ))
                frame_error = match.groupdict().get("error")
                if frame_error and not block.exception:
                    block.exception, _ = diagnostic(frame_error)
            elif line.startswith(("E ", "> ")):
                detail = line[1:].strip()
                exception, message = diagnostic(detail)
                if exception:
                    block.exception = exception
                if detail.startswith("assert ") or (exception == "AssertionError" and message):
                    block.assertion = block.assertion or ref
                    block.message = message
                elif message and not block.message:
                    block.message = message
                block.evidence.append(ref)
        elif line and classify(None, None, line, None) != "unknown":
            exception, message = diagnostic(line.removeprefix("##[error]"))
            result.findings.append(Finding([ref], exception=exception, message=message, step=step, step_index=step_index))

    _end_block(block, blocks)
    result.findings.extend(blocks)
    if any(f.stage or f.test_id for f in result.findings):
        result.test_outcome = "failed"
    if sessions_with_output - terminal_sessions:
        result.diagnostics.append("Pytest output is missing a final summary for one or more sessions.")
    if result.test_outcome == "failed" and not result.findings:
        result.diagnostics.append("Pytest reported failures without individual failure details.")
    return result
