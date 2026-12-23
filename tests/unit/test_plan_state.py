from concurrent.futures import ThreadPoolExecutor

import pytest

from ci_agent.investigation.plan_models import Allowance, ExperimentBudgets, ExperimentPlan, ProposalSet
from ci_agent.investigation.plan_state import CheckpointError, PlanStore
from ci_agent.sandbox.actions import DEFAULT_PROFILE, TestInvocation as Invocation, TestSelection as Selection


def plan(*, invocations=4, seconds=600, refinements=2):
    commit = "a" * 40
    actions = [
        Invocation(
            id=f"action-{index:024x}", role=role, ordinal=index, revision=commit, profile_id=DEFAULT_PROFILE.id,
            selection=Selection(node_id="test_rule.py::test_rule"), timeout_seconds=120, expected="observe",
        )
        for index, role in enumerate(("baseline", "hunk_reversal", "restored_baseline"), 1)
    ]
    return ExperimentPlan(
        id="plan-" + "a" * 24, status="ready", investigated_revision=commit,
        budgets=ExperimentBudgets(diagnosis=Allowance(invocations=invocations, elapsed_seconds=seconds, refinements=refinements)),
        profiles=[DEFAULT_PROFILE], hunks=[], actions=actions, comparisons=[], diagnostics=[], stop_conditions=[],
    )


def test_resume_retries_only_explicitly_and_preserves_restored_baseline(tmp_path):
    record = plan()
    path = tmp_path / "progress.sqlite"
    store = PlanStore(path, clock=lambda: 100.0)
    assert store.save(record).next_action == record.actions[0].id
    first = store.reserve_next()
    store.finish(first.invocation, "completed")
    repeated = store.finish(first.invocation, "completed")
    assert repeated.invocations_used == 1
    reservation = store.reserve_next()
    resumed = PlanStore(path, clock=lambda: 102.0)
    assert resumed.inspect()[1].in_progress == reservation.action_id
    with pytest.raises(CheckpointError, match="still in progress"):
        resumed.reserve_next()
    progress = resumed.finish(reservation.invocation, "interrupted")
    assert progress.next_action == record.actions[2].id
    retry = resumed.reserve_next(retry=reservation.action_id)
    resumed.finish(retry.invocation, "completed")
    baseline = resumed.reserve_next()
    assert baseline.action_id == record.actions[2].id
    finished = resumed.finish(baseline.invocation, "completed")
    assert finished.completed == [item.id for item in record.actions]
    assert finished.invocations_remaining == 0
    assert resumed.save(record).invocations_used == 4


def test_retry_cannot_take_the_remaining_control_slot(tmp_path):
    record = plan(invocations=3)
    store = PlanStore(tmp_path / "limited.sqlite", clock=lambda: 100.0)
    store.save(record)
    first = store.reserve_next()
    store.finish(first.invocation, "completed")
    interrupted = store.reserve_next()
    store.finish(interrupted.invocation, "interrupted")
    with pytest.raises(CheckpointError, match="planned controls"):
        store.reserve_next(retry=interrupted.action_id)
    assert store.reserve_next().action_id == record.actions[2].id


def test_time_and_refinements_survive_reopening_without_charging_other_phases(tmp_path):
    record = plan(seconds=10, refinements=2)
    path = tmp_path / "timed.sqlite"
    store = PlanStore(path, clock=lambda: 100.0)
    store.save(record)
    desired = store.reserve_refinement()
    assert desired.refinements_remaining == 1 and desired.invocations_used == 0
    resumed = PlanStore(path, clock=lambda: 109.0)
    refined = resumed.reserve_refinement()
    assert refined.refinements_remaining == 0
    assert resumed.reserve_next().timeout_seconds == 1
    expired = PlanStore(path, clock=lambda: 111.0)
    expired.finish(1, "interrupted")
    with pytest.raises(CheckpointError, match="exhausted"):
        expired.reserve_next()
    stored_plan, snapshot = expired.inspect()
    assert snapshot.seconds_remaining == 0 and snapshot.elapsed_seconds == 11
    assert stored_plan.budgets.patch == record.budgets.patch and stored_plan.budgets.validation == record.budgets.validation


def test_concurrent_callers_cannot_reserve_the_same_action_twice(tmp_path):
    store = PlanStore(tmp_path / "atomic.sqlite", clock=lambda: 100.0)
    store.save(plan())

    def reserve(_):
        try:
            return store.reserve_next()
        except CheckpointError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(reserve, range(2)))
    assert sum(result is not None for result in results) == 1
    assert store.inspect()[1].invocations_used == 1


@pytest.mark.parametrize("proposal", [
    {"kind": "execute_shell", "hypothesis_id": "failure-1-h1"},
    {"kind": "run_test", "hypothesis_id": "failure-1-h1", "args": ["--help"]},
    {"kind": "repeat_test", "hypothesis_id": "failure-1-h1", "runs": 13},
])
def test_proposal_schema_rejects_untyped_actions_and_excessive_repeats(proposal):
    with pytest.raises(ValueError):
        ProposalSet.model_validate({"proposals": [proposal]})
