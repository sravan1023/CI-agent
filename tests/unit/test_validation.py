from copy import deepcopy

import pytest

from ci_agent.sandbox.actions import DEFAULT_PROFILE
from ci_agent.sandbox.docker_backend import DockerOutput
from ci_agent.sandbox.results import ExperimentResult, FailureMatch, TestObservation as Observation
from ci_agent.sandbox.runner import _record_tool
from ci_agent.validation.evaluate import check_status, decide
from ci_agent.validation.models import ValidationReport
from ci_agent.validation.run import _checks

TARGET = "tests/test_shipping.py::test_threshold"
NEIGHBOR = "tests/test_shipping.py::test_below_threshold"
ORIGINAL = "original-threshold-assertion"


def _result(nodes=(), failures=None, *, skipped=()):
    failures = failures or {}
    return ExperimentResult(
        action_id="action", invocation=1, revision="a" * 40, profile_id=DEFAULT_PROFILE.id,
        image_id="sha256:" + "b" * 64, role="baseline",
        status="failed" if failures else "blocked" if skipped or not nodes else "passed",
        duration_seconds=0.1, exit_code=1 if failures else 0, collected=list(nodes), started=list(nodes),
        observations=[Observation(
            node_id=node, stage="call", outcome="failed" if node in failures else "skipped" if node in skipped else "passed",
        ) for node in nodes],
        failure_matches=[FailureMatch(node_id=node, stage="call", signature=signature) for node, signature in failures.items()],
    )


@pytest.fixture
def validation():
    report = ValidationReport(
        id="validation", candidate_id="candidate", failure_id="failure-1", base_revision="a" * 40,
        patch_digest="b" * 64, evidence_revision=1, target=TARGET, original_signature=ORIGINAL,
        image_id="sha256:" + "b" * 64, profile=DEFAULT_PROFILE, max_runs=10, max_seconds=600,
        checks=_checks(TARGET, "src/shipping.py"),
    )
    for check in report.checks:
        nodes = (TARGET,) if check.kind == "target" else (TARGET, NEIGHBOR)
        if check.selection:
            check.observation = _result(nodes, {TARGET: ORIGINAL} if check.side == "baseline" else {})
        else:
            check.observation = _result().model_copy(update={"status": "passed"})
        check.status = check_status(check.observation)
    return report


def replace(report, side, kind, observation):
    check = next(item for item in report.checks if item.side == side and item.kind == kind)
    check.observation = observation
    check.status = check_status(observation)


def test_complete_validation_verifies(validation):
    decide(validation)
    assert validation.status == "verified" and validation.target_recovered


def test_persisting_target_fails_even_when_isolated_candidate_target_passes(validation):
    replace(validation, "candidate", "related", _result((TARGET, NEIGHBOR), {TARGET: ORIGINAL}))
    decide(validation)
    assert validation.status == "failed" and validation.target_recovered


def test_new_regression_and_preexisting_failure_have_different_verdicts(validation):
    baseline = _result((TARGET, NEIGHBOR), {TARGET: ORIGINAL, NEIGHBOR: "old"})
    replace(validation, "baseline", "suite", baseline)
    replace(validation, "candidate", "suite", _result((TARGET, NEIGHBOR), {NEIGHBOR: "old"}))
    old = deepcopy(validation)
    decide(old)
    assert old.status == "unverified" and old.target_recovered
    assert any(finding.signature == "old" for finding in old.preexisting_failures)
    replace(validation, "candidate", "suite", _result((TARGET, NEIGHBOR), {NEIGHBOR: "new"}))
    decide(validation)
    assert validation.status == "failed" and validation.regressions[0].signature == "new"


def test_unrelated_skip_does_not_hide_a_demonstrated_regression(validation):
    other = "tests/test_shipping.py::test_unavailable_service"
    nodes = (TARGET, NEIGHBOR, other)
    replace(validation, "baseline", "suite", _result(nodes, {TARGET: ORIGINAL}, skipped=(other,)))
    replace(validation, "candidate", "suite", _result(nodes, {NEIGHBOR: "new"}, skipped=(other,)))
    decide(validation)
    assert validation.status == "failed" and validation.regressions[0].subject == NEIGHBOR


@pytest.mark.parametrize(("side", "kind", "nodes", "skipped", "expected"), [
    ("candidate", "target", (), (), "unavailable"),
    ("candidate", "target", (TARGET,), (TARGET,), "skipped"),
    ("baseline", "target", (TARGET,), (), "passed"),
    ("candidate", "suite", (TARGET,), (), "passed"),
    ("candidate", "lint", (), (), "unavailable"),
])
def test_incomplete_evidence_prevents_verification(validation, side, kind, nodes, skipped, expected):
    result = _result(nodes, skipped=skipped)
    assert check_status(result) == expected
    replace(validation, side, kind, result)
    decide(validation)
    assert validation.status == "unverified"


def test_tool_requires_a_typed_result_and_preserves_findings():
    result = _result()
    _record_tool(result, DockerOutput(0, stdout=b"passed\n"), "marker", "--ci-lint")
    assert result.status == "blocked" and result.prerequisite_failure
    result = _result()
    raw = b'src/shipping.py:2:3: F821 Undefined name `threshold`\nmarker{"tool":"--ci-lint","exit_code":1}\n'
    _record_tool(result, DockerOutput(1, stdout=raw), "marker", "--ci-lint")
    assert result.status == "failed" and result.tool_findings == ["src/shipping.py F821 Undefined name `threshold`"]
