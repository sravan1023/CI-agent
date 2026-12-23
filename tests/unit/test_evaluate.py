from pathlib import Path

import pytest

from ci_agent.investigation.case import CaseSummary, FailureSubject
from ci_agent.investigation.evaluate import evaluate
from ci_agent.investigation.models import Hypothesis, HypothesisLocation, Prediction
from ci_agent.investigation.plan_models import ComparisonPlan, ExperimentBudgets, ExperimentPlan
from ci_agent.investigation.plan_state import InvestigationRecord, PlanStore
from ci_agent.investigation.planner import stable_id
from ci_agent.sandbox.actions import (
    DEFAULT_PROFILE, HunkReference, OrderedSelection, TestInvocation as Invocation, TestSelection as Selection,
)
from ci_agent.sandbox.results import ExperimentResult, FailureMatch, TestObservation as Observation

NODE = "tests/test_shipping.py::test_exact_threshold"
PATH = NODE.partition("::")[0]
SIGNATURE = "v1:" + "a" * 64
REVISION = "a" * 40
BASE = "b" * 40
IMAGE = "sha256:" + "f" * 64


def create_plan(actions, comparisons, hunks):
    budgets = ExperimentBudgets()
    data = dict(
        revision=REVISION, budgets=budgets.model_dump(mode="json"),
        actions=[action.model_dump(mode="json") for action in actions],
        profiles=[DEFAULT_PROFILE.model_dump(mode="json")],
        comparisons=[comparison.model_dump(mode="json") for comparison in comparisons],
        hunks=[hunk.model_dump(mode="json") for hunk in hunks],
    )
    return ExperimentPlan(
        id=stable_id("plan", data), status="ready", investigated_revision=REVISION,
        budgets=budgets, profiles=[DEFAULT_PROFILE], actions=actions, comparisons=comparisons,
        hunks=hunks, diagnostics=[], stop_conditions=[],
    )


def action(index, role, revision=REVISION, hunk_id=None, selection=None):
    return Invocation(
        id=f"action-{index:024x}", role=role, ordinal=index, revision=revision, profile_id=DEFAULT_PROFILE.id,
        selection=selection or Selection(node_id=NODE), hunk_id=hunk_id, timeout_seconds=10, expected="observe",
    )


def result(trial, status, *, invocation=None):
    failed = status == "failed"
    selected = trial.selection.node_ids if trial.selection.kind == "ordered" else [trial.selection.node_id]
    return ExperimentResult(
        action_id=trial.id, invocation=invocation or trial.ordinal, revision=trial.revision,
        profile_id=trial.profile_id, image_id=IMAGE, role=trial.role, hunk_id=trial.hunk_id,
        status=status, duration_seconds=1.0, exit_code=1 if failed else 0,
        selected=selected, collected=selected, started=selected,
        observations=[Observation(
            node_id=target, stage="call", outcome="failed" if failed and target == NODE else "passed",
        ) for target in selected],
        failure_signatures=[SIGNATURE] if failed else [],
        failure_matches=[FailureMatch(node_id=NODE, stage="call", signature=SIGNATURE)] if failed else [],
        test_sources={PATH: "b" * 64}, snapshot_digest=("d" if trial.hunk_id else "c") * 64,
    )


def save_record(folder: Path, plan, results, subjects=None):
    store = PlanStore(folder / "case.sqlite")
    store.save(plan, CaseSummary(job="pytest", revision=REVISION, failures=subjects or [
        FailureSubject(id="failure-1", signature=SIGNATURE, test_id=NODE),
    ]))
    for observation in results:
        attempt = store.reserve_next(expected_action=observation.action_id)
        assert attempt.invocation == observation.invocation
        store.finish(attempt.invocation, "completed", observation)
    return store


@pytest.fixture
def shipping_record(tmp_path):
    hunk = HunkReference(
        id="hunk-" + "a" * 24, base=BASE, revision=REVISION, path="src/shipping.py",
        old_blob="a" * 40, new_blob="b" * 40, old_start=1, old_count=2, new_start=1, new_count=2,
    )
    actions = [action(1, "baseline"), action(2, "revision_control", BASE),
               action(3, "hunk_reversal", hunk_id=hunk.id), action(4, "restored_baseline")]
    comparison = ComparisonPlan(
        failure_id="failure-1", expected_failure_signature=SIGNATURE, hypothesis_ids=["h1", "h2"],
        predictions={}, factor="hunk", control_id=actions[0].id, trial_id=actions[2].id,
        restored_control_id=actions[3].id, falsifier="The same failure persists.",
    )
    plan = create_plan(actions, [comparison], [hunk])
    hypotheses = [
        Hypothesis(
            id=identifier, failure_id="failure-1", mechanism=path, supporting_evidence_ids=[],
            conflicting_evidence_ids=[], location=HypothesisLocation(path=path, start_line=2, evidence_id="e1"),
            prediction=Prediction(condition="Reverse the comparison", expected_observation=expected, falsifying_observation=falsifier),
        )
        for identifier, path, expected, falsifier in (
            ("h1", hunk.path, "Passes", "Fails again"), ("h2", PATH, "Fails again", "Passes"),
        )
    ]
    subjects = [FailureSubject(id="failure-1", signature=SIGNATURE, test_id=NODE, hypotheses=hypotheses)]
    results = [result(trial, state) for trial, state in zip(actions, ("failed", "passed", "passed", "failed"))]
    return save_record(tmp_path, plan, results, subjects).investigation()


def test_controlled_shipping_sequence_confirms_and_cites_exact_runs(shipping_record):
    report = evaluate(shipping_record)
    decision, = report.failures
    assert (decision.diagnosis, decision.fix_status) == ("confirmed", "none")
    assert decision.cause.path == "src/shipping.py"
    assert decision.cause.evidence_ids == ["run-1", "run-3", "run-4"]
    assert [hypothesis.state for hypothesis in decision.hypothesis_assessments] == ["supported", "contradicted"]
    assert evaluate(shipping_record) == report


@pytest.mark.parametrize("broken", ["missing_control", "different_image", "changed_test", "old_checkpoint",
                                   "different_signature", "skipped", "wrong_target", "other_test_signature"])
def test_incomplete_or_conflicting_controls_cannot_confirm(shipping_record, broken):
    results = list(shipping_record.results)
    trial = results[2]
    if broken == "missing_control":
        results.pop()
    elif broken == "different_image":
        results[2] = trial.model_copy(update={"image_id": "sha256:" + "a" * 64})
    elif broken == "changed_test":
        results[2] = trial.model_copy(update={"test_sources": {PATH: "a" * 64}})
    elif broken == "old_checkpoint":
        results[2] = trial.model_copy(update={"snapshot_digest": None, "test_sources": {}})
    elif broken == "different_signature":
        results[3] = results[3].model_copy(update={"failure_signatures": ["another signature"]})
    elif broken == "skipped":
        results[2] = trial.model_copy(update={"observations": [Observation(node_id=NODE, stage="call", outcome="skipped")]})
    elif broken == "wrong_target":
        results[2] = trial.model_copy(update={"started": ["test_other.py::test_other"]})
    else:
        results[3] = results[3].model_copy(update={
            "failure_matches": [FailureMatch(node_id="test_other.py::test_other", stage="call", signature=SIGNATURE)],
        })
    report = evaluate(shipping_record._replace(results=results))
    decision, = report.failures
    assert decision.diagnosis == "inconclusive" and decision.cause is None


def test_other_failure_is_visible_and_missing_runner_is_blocked(shipping_record):
    extra = FailureSubject(id="failure-2", signature="v1:" + "b" * 64, test_id="test_other.py::test_other")
    record = shipping_record._replace(case=shipping_record.case.model_copy(update={
        "failures": [*shipping_record.case.failures, extra],
    }))
    assert [item.diagnosis for item in evaluate(record).failures] == ["confirmed", "inconclusive"]
    blocked = evaluate(record._replace(results=[]), stop_reason="Docker is unavailable.", prerequisite_failure=True)
    assert blocked.failures[0].diagnosis == "blocked"
    assert blocked.failures[0].reason == "Docker is unavailable."
    missing_runner = shipping_record.results[0].model_copy(update={
        "status": "blocked", "prerequisite_failure": True, "diagnostic": "The test runner could not start.",
    })
    replayed = evaluate(shipping_record._replace(results=[missing_runner]))
    assert replayed.failures[0].diagnosis == "blocked"
    assert replayed.failures[0].reason == "The test runner could not start."


def test_scope_order_dependency_is_narrowed_without_a_confirmed_mechanism(tmp_path):
    actions = [action(1, "baseline"), action(2, "ordered_control", selection=OrderedSelection(
        node_ids=["tests/test_shipping.py::test_predecessor", NODE],
    ))]
    comparison = ComparisonPlan(
        failure_id="failure-1", expected_failure_signature=SIGNATURE, hypothesis_ids=[],
        predictions={}, factor="order", control_id=actions[0].id, trial_id=actions[1].id, falsifier="Both pass.",
    )
    plan = create_plan(actions, [comparison], [])
    store = save_record(tmp_path, plan, [result(actions[0], "passed"), result(actions[1], "failed")])
    decision, = evaluate(store.investigation()).failures
    assert decision.diagnosis == "inconclusive"
    assert any("state mechanism remains unresolved" in note for note in decision.observations)


def test_fixed_condition_mixed_outcomes_count_valid_runs_once(tmp_path):
    actions = [action(1, "baseline"), action(2, "repeat"), action(3, "repeat")]
    comparisons = [
        ComparisonPlan(
            failure_id="failure-1", expected_failure_signature=SIGNATURE, hypothesis_ids=[],
            predictions={}, factor="repetition", control_id=actions[0].id, trial_id=trial.id, falsifier="Consistent outcomes.",
        ) for trial in actions[1:]
    ]
    plan = create_plan(actions, comparisons, [])
    outcomes = [result(trial, status) for trial, status in zip(actions, ("failed", "passed", "failed"))]
    saved = save_record(tmp_path, plan, outcomes).investigation()
    report = evaluate(saved._replace(results=[*outcomes, outcomes[0]]))
    decision, = report.failures
    assert decision.repeats.matching_failures == 2 and decision.repeats.passes == 1
    assert any("Suspected flakiness" in note for note in decision.observations)
    assert len(decision.evidence) == 3 and decision.diagnosis == "inconclusive"


def test_repetition_counts_timeouts_and_skips_when_all_attempts_are_unusable(tmp_path):
    actions = [action(1, "baseline"), action(2, "repeat")]
    comparison = ComparisonPlan(
        failure_id="failure-1", expected_failure_signature=SIGNATURE, hypothesis_ids=[], predictions={},
        factor="repetition", control_id=actions[0].id, trial_id=actions[1].id, falsifier="Consistent outcomes.",
    )
    plan = create_plan(actions, [comparison], [])
    empty = save_record(tmp_path, plan, []).investigation()
    timeout = result(actions[0], "timed_out")
    skip = result(actions[1], "blocked").model_copy(update={
        "observations": [Observation(node_id=NODE, stage="setup", outcome="skipped")],
    })
    decision, = evaluate(empty._replace(results=[timeout, skip])).failures
    assert decision.repeats.timed_out == decision.repeats.skipped == 1
    assert decision.repeats.matching_failures == decision.repeats.passes == 0
