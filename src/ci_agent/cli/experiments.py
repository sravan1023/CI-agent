"""CLI options and output for the dry-run experiment planner."""

import argparse
import json
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from ci_agent.investigation.capture import capture_case
from ci_agent.investigation.plan_models import Allowance, ExperimentBudgets, ExperimentPlan, ProposalSet
from ci_agent.investigation.plan_state import PlanProgress, PlanStore
from ci_agent.investigation.planner import build_plan
from ci_agent.models import Analysis
from ci_agent.sandbox.actions import DEFAULT_PROFILE, OrderedSelection, RunnerProfile


def add_plan_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--plan", action="store_true", help="Print a dry-run experiment plan.")
    command.add_argument("--plan-state", type=Path, help="Save the plan in a local SQLite checkpoint.")
    command.add_argument("--plan-proposals", type=Path, help="Optional JSON file of typed experiment proposals.")
    command.add_argument("--runner-profiles", type=Path, help="Operator-approved runner profiles in a JSON array.")
    command.add_argument("--runner-profile", help="Baseline runner profile ID. Defaults to pytest-default.")
    command.add_argument("--plan-runs", type=int, help="Diagnosis invocation limit. Defaults to 12.")
    command.add_argument("--plan-seconds", type=int, help="Diagnosis time budget. Defaults to 600 seconds.")
    command.add_argument("--plan-refinements", type=int, help="Diagnosis model refinement limit. Defaults to 2.")


def _read_input(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError("Expected a local input file.")
    with path.open("rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError("Planner input files must be at most 64 KiB.")
    return data


def read_plan_options(args: argparse.Namespace) -> dict:
    supplied = (
        args.plan_state, args.plan_proposals, args.runner_profiles, args.runner_profile,
        args.plan_runs, args.plan_seconds, args.plan_refinements,
    )
    if not args.plan:
        if any(value is not None for value in supplied):
            raise ValueError("Experiment planning options require --plan.")
        return {}
    try:
        limits = Allowance(
            invocations=12 if args.plan_runs is None else args.plan_runs,
            elapsed_seconds=600 if args.plan_seconds is None else args.plan_seconds,
            refinements=2 if args.plan_refinements is None else args.plan_refinements,
        )
    except ValidationError:
        raise ValueError("The diagnosis budget is outside its permitted range.") from None
    profiles = None
    proposals = None
    if args.runner_profiles:
        try:
            profiles = TypeAdapter(list[RunnerProfile]).validate_json(_read_input(args.runner_profiles))
            if not 1 <= len(profiles) <= 32:
                raise ValueError
        except (OSError, ValueError):
            raise ValueError("Could not read a valid approved runner profile list.") from None
    if args.plan_proposals:
        try:
            proposals = ProposalSet.model_validate_json(_read_input(args.plan_proposals))
        except (OSError, ValueError):
            raise ValueError("Could not read valid typed experiment proposals.") from None
    return dict(
        budgets=ExperimentBudgets(diagnosis=limits), profiles=profiles,
        profile_id=args.runner_profile or DEFAULT_PROFILE.id, proposals=proposals,
    )


def prepare_plan(
    analysis: Analysis, options: dict, state_path: Path | None,
) -> tuple[ExperimentPlan, PlanProgress | None]:
    plan = build_plan(analysis, **options)
    progress = PlanStore(state_path).save(plan, capture_case(analysis, plan)) if state_path is not None else None
    return plan, progress


def plan_text(plan: ExperimentPlan, progress: PlanProgress | None) -> str:
    limits = plan.budgets.diagnosis
    lines = [
        f"Experiment plan ({plan.status}, dry run) {plan.id}",
        f"  Diagnosis budget: {limits.invocations} invocations, {limits.elapsed_seconds}s, {limits.refinements} refinements",
    ]
    for action in plan.actions:
        selection = action.selection
        if isinstance(selection, OrderedSelection):
            subject = " then ".join(selection.node_ids) + " (one process)"
        else:
            subject = getattr(selection, "node_id", getattr(selection, "path", "whole suite"))
        hunk = f", hunk {action.hunk_id}" if action.hunk_id else ""
        lines.append(
            f"  {action.ordinal}. {action.role.replace('_', ' ')} [{action.id}] "
            f"{subject} on {action.revision} ({action.profile_id}{hunk}, {action.timeout_seconds}s)"
        )
        lines.append(f"     Expected observation: {action.expected.replace('_', ' ')}")
    for comparison in plan.comparisons:
        lines.append(f"  Compare {comparison.factor.replace('_', ' ')} for {', '.join(comparison.hypothesis_ids)}")
        if comparison.restored_control_id:
            lines.append(f"    Restored control: {comparison.restored_control_id}")
        lines.append(f"    Falsifier: {comparison.falsifier}")
    lines.extend(f"  {note}" for note in plan.diagnostics)
    if progress is not None:
        lines.append(
            f"  Checkpoint: {len(progress.completed)} completed, {len(progress.interrupted)} interrupted, "
            f"{progress.invocations_remaining} invocations and {progress.seconds_remaining}s remaining"
        )
        if progress.next_action:
            lines.append(f"  Next action: {progress.next_action}")
        elif progress.stop_reason:
            lines.append(f"  {progress.stop_reason}")
    return "\n".join(lines)


def plan_payload(plan: ExperimentPlan, progress: PlanProgress | None) -> dict:
    payload = {"experiment_plan": plan.model_dump(mode="json")}
    if progress is not None:
        payload["experiment_progress"] = progress.model_dump(mode="json")
    return payload


def inspect_plan(path: Path, output_format: str) -> int:
    plan, progress, results = PlanStore(path).report()
    if output_format == "json":
        payload = plan_payload(plan, progress)
        if results:
            payload["experiment_results"] = [result.model_dump(mode="json") for result in results]
        print(json.dumps(payload, indent=2))
    else:
        print(plan_text(plan, progress))
        for result in results:
            print(f"  Recorded invocation {result.invocation}: {result.status} [{result.action_id}]")
    return int(plan.status == "blocked")
