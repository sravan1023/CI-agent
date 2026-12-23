from pathlib import Path

import pytest

from ci_agent import analysis
from ci_agent.analysis import InputError, analyze

FIXTURES = Path(__file__).parents[1] / "fixtures"
SHIPPING = FIXTURES / "shipping" / "actions.log"
REPORT = FIXTURES / "shipping" / "junit.xml"


def test_shipping_trace_and_report_share_one_failure():
    result = analyze(SHIPPING, REPORT)

    assert result.completeness == "complete"
    assert result.job == "python-tests"
    assert result.job_outcome == result.test_outcome == "failed"
    assert result.steps[-1].exit_code == 1
    failure, = result.failures
    assert failure.test_id == "tests/test_shipping.py::test_exact_threshold"
    assert failure.exception == "AssertionError"
    assert failure.message == "assert False"
    assert failure.diagnosis == "pending"
    assert failure.assertion.location == "line 10"
    assert "5000" in failure.assertion.excerpt
    observation, = failure.observations
    frame, = observation.frames
    assert (frame.path, frame.line, frame.evidence.location) == ("tests/test_shipping.py", 9, "line 13")
    assert {(e.source, e.location) for e in observation.evidence} >= {
        ("log", "line 15"), ("log", "line 16"), ("report", "testcase 2, result 1"),
    }


def test_two_failures_from_one_job_are_independent():
    first, second = analyze(FIXTURES / "multiple.log").failures
    assert first.id != second.id
    assert first.signature != second.signature
    assert first.test_id.endswith("::test_exact_threshold")
    assert second.test_id.endswith("::test_refund")


def test_parameter_ids_and_exception_types_have_distinct_signatures(tmp_path):
    log = tmp_path / "pytest.log"
    log.write_text(
        "FAILED tests/test_rule.py::test_rule[50 - boundary] - AssertionError: assert False\n"
        "FAILED tests/test_rule.py::test_rule[51] - AssertionError: assert False\n"
        "FAILED tests/test_rule.py::test_rule[51] - ValueError: assert False\n"
        "3 failed in 0.1s\n",
        encoding="utf-8",
    )
    failures = analyze(log).failures
    assert len({case.signature for case in failures}) == 3
    assert failures[0].test_id.endswith("[50 - boundary]")


def test_runner_path_ansi_and_timestamp_do_not_change_signature(tmp_path):
    log = tmp_path / "pytest.log"
    paths = (r"D:\a\sample\sample\tests\test_rule.py", "/home/runner/work/sample/sample/tests/test_rule.py")
    signatures = []
    for path in paths:
        log.write_text(
            f"2026-01-01T00:00:00.0Z \x1b[31mFAILED {path}::test_rule - assert 49 == 50\x1b[0m\n"
            "1 failed in 0.01s\n", encoding="utf-8",
        )
        failure, = analyze(log).failures
        signatures.append(failure.signature)
        assert failure.message == "assert 49 == 50"
        assert "\\" not in failure.test_id
    assert signatures[0] == signatures[1]


def test_conflicting_xml_failure_remains_separate(tmp_path):
    report = tmp_path / "junit.xml"
    report.write_text(REPORT.read_text(encoding="utf-8").replace("assert False", "ValueError: bad price"), encoding="utf-8")
    result = analyze(SHIPPING, report)
    assert result.completeness == "partial"
    assert len(result.failures) == 2
    assert result.failures[0].observations[0].evidence[0].source == "log"
    assert result.failures[1].observations[0].evidence[0].source == "report"


def test_report_pass_conflict_preserves_both_outcomes(tmp_path):
    report = tmp_path / "junit.xml"
    report.write_text(
        '<testsuite><testcase classname="tests.test_shipping" name="test_exact_threshold"/></testsuite>',
        encoding="utf-8",
    )
    result = analyze(SHIPPING, report)
    assert result.completeness == "partial"
    assert result.failures[0].observations[0].evidence[-1].excerpt == "passed"


def test_reruns_keep_observations_of_the_same_signature(tmp_path):
    log = tmp_path / "repeated.log"
    log.write_text(
        ("============================= test session starts ==============================\n"
         "FAILED tests/test_rule.py::test_rule - assert False\n1 failed in 0.01s\n") * 2,
        encoding="utf-8",
    )
    failure, = analyze(log).failures
    assert [observation.session for observation in failure.observations] == [1, 2]


def test_collection_and_dependency_categories():
    collection, = analyze(FIXTURES / "collection.log").failures
    dependency, = analyze(FIXTURES / "dependency.log").failures
    assert (collection.category, collection.stage, collection.test_id) == ("collection", "collection", None)
    assert dependency.category == "dependency"
    assert dependency.test_id is None


def test_truncated_log_keeps_assertion_and_leaves_job_unknown():
    result = analyze(FIXTURES / "truncated.log")
    assert result.completeness == "partial"
    assert result.job_outcome == "unknown"
    assert result.test_outcome == "failed"
    assert result.failures[0].assertion.location == "line 3"


def test_positive_pass_and_missing_outcomes_are_distinct(tmp_path):
    result = analyze(FIXTURES / "pass.log")
    assert result.job_outcome == result.test_outcome == "passed"
    log = tmp_path / "unknown.log"
    log.write_text("Starting workflow\n", encoding="utf-8")
    result = analyze(log)
    assert result.job_outcome == result.test_outcome == "unknown"
    assert result.completeness == "partial"


@pytest.mark.parametrize("markup", ["<testsuite>", "<!DOCTYPE testsuite><testsuite/>", "<manifest/>"])
def test_bad_or_unsupported_xml_leaves_log_usable(tmp_path, markup):
    report = tmp_path / "invalid.xml"
    report.write_text(markup, encoding="utf-8")
    result = analyze(SHIPPING, report)
    assert result.completeness == "partial"
    assert len(result.failures) == 1
    assert "JUnit report" in result.diagnostics[0]


def test_bounded_inputs_retain_log_prefix(monkeypatch):
    monkeypatch.setattr(analysis, "MAX_LOG_BYTES", SHIPPING.stat().st_size - 1)
    monkeypatch.setattr(analysis, "MAX_REPORT_BYTES", 30)
    result = analyze(SHIPPING, REPORT)
    assert result.completeness == "partial"
    assert any("Log exceeded" in note for note in result.diagnostics)
    assert any("JUnit report exceeded" in note for note in result.diagnostics)
    assert result.failures[0].assertion.location == "line 10"


def test_blank_log_is_invalid(tmp_path):
    log = tmp_path / "empty.log"
    log.write_text("\n", encoding="utf-8")
    with pytest.raises(InputError, match="required log"):
        analyze(log)
