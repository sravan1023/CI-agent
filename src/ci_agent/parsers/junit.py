"""Read failure evidence from a pytest-style JUnit report."""

from dataclasses import dataclass, field
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from ci_agent.models import Evidence
from ci_agent.parsers.common import Finding, clean, diagnostic, normalize_path


@dataclass
class ReportResult:
    findings: list[Finding] = field(default_factory=list)
    other_cases: list[Finding] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)


def _tag(element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def parse_report(data: bytes) -> ReportResult:
    try:
        root = ElementTree.fromstring(data, forbid_dtd=True)
    except (ParseError, DefusedXmlException, LookupError, ValueError):
        return ReportResult(diagnostics=["JUnit report is malformed or uses unsupported XML."])
    if _tag(root) not in {"testsuites", "testsuite"}:
        return ReportResult(diagnostics=["JUnit report has an unsupported root element."])

    result = ReportResult()
    cases = (element for element in root.iter() if _tag(element) == "testcase")
    for index, case in enumerate(cases, 1):
        name = clean(case.get("name", ""))
        suite = clean(case.get("classname", ""))
        file = normalize_path(clean(case.get("file", "")))
        if not name:
            result.diagnostics.append(f"JUnit testcase {index} has no name.")
        node = None
        if file.endswith(".py") and name:
            module = file.removesuffix(".py").replace("/", ".")
            class_name = suite.removeprefix(module + ".") if suite.startswith(module + ".") else ""
            selector = class_name.replace(".", "::") + "::" + name if class_name else name
            node = f"{file}::{selector}"
        entries = [entry for entry in case if _tag(entry) in {"failure", "error", "skipped"}]
        if not entries or all(_tag(entry) == "skipped" for entry in entries):
            status = "skipped" if entries else "passed"
            ref = Evidence(source="report", location=f"testcase {index}", excerpt=status)
            result.other_cases.append(Finding([ref], case_name=name, suite=suite, test_id=node))
            continue
        for ordinal, entry in enumerate(entries, 1):
            kind = _tag(entry)
            if kind == "skipped":
                continue
            value = clean(entry.get("message") or entry.text or "")
            exception, message = diagnostic(value, clean(entry.get("type", "")))
            source = Evidence(source="report", location=f"testcase {index}, result {ordinal}", excerpt=value)
            stage = "call" if kind == "failure" else None
            if kind == "error":
                for known_stage in ("setup", "teardown", "collection"):
                    if value.lower().startswith(f"failed on {known_stage}"):
                        stage = known_stage
                        break
            assertion = source if exception == "AssertionError" or (message or "").startswith("assert ") else None
            result.findings.append(Finding(
                [source], test_id=node, case_name=name, suite=suite, stage=stage, exception=exception,
                message=message, assertion=assertion,
            ))
    return result
