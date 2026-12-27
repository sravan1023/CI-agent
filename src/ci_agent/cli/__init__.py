"""Command-line interface for offline CI analysis."""

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from ci_agent.analysis import InputError, analyze
from ci_agent.cli.dashboard import add_dashboard_command, serve_dashboard
from ci_agent.cli.experiments import add_plan_options, inspect_plan, plan_payload, plan_text, prepare_plan, read_plan_options
from ci_agent.cli.github import add_github_commands, github_command
from ci_agent.cli.investigation import add_investigation_commands, investigation_command
from ci_agent.cli.patch import add_patch_command, patch_command
from ci_agent.cli.run_plan import add_run_command, execute_run_command
from ci_agent.cli.validation import add_validation_command, validation_command
from ci_agent.investigation.hypotheses import run_hypotheses
from ci_agent.investigation.models import HypothesisReport
from ci_agent.investigation.plan_state import CheckpointError
from ci_agent.localization.models import Localization
from ci_agent.models import Analysis
from ci_agent.repository.models import RepositoryContext


def _hypotheses_text(report: HypothesisReport, localization: Localization | None) -> list[str]:
    lines = [f"Hypotheses ({report.provider}, {report.prompt_version})"]
    refs = {
        ref.id: f"{ref.source} {ref.location}" if ref.source != "git" else ref.location
        for failure in localization.failures for ref in failure.evidence
    } if localization else {}
    if not report.failures:
        lines.append("  No failures for hypothesis generation.")
    for failure in report.failures:
        lines.append(f"  {failure.failure_id} ({failure.status})")
        for hypothesis in failure.hypotheses:
            lines.append(f"    {hypothesis.id}  {hypothesis.mechanism}")
            if hypothesis.location:
                lines.append(f"      Location: {refs.get(hypothesis.location.evidence_id, hypothesis.location.path)}")
            for label, ids in (
                ("Supports", hypothesis.supporting_evidence_ids), ("Conflicts", hypothesis.conflicting_evidence_ids),
            ):
                if ids:
                    lines.append(f"      {label}: " + ", ".join(f"{refs.get(item, item)} [{item}]" for item in ids))
            lines.append(f"      If: {hypothesis.prediction.condition}")
            lines.append(f"      Expect: {hypothesis.prediction.expected_observation}")
            lines.append(f"      Rules it out: {hypothesis.prediction.falsifying_observation}")
        lines.extend(f"    {note}" for note in failure.diagnostics)
    return lines


def _localization_text(localization: Localization) -> list[str]:
    lines = ["Suspected files (ranking points)"]
    if localization.exploratory:
        lines.append("  Ranking is based on exploratory local HEAD.")
    if not localization.failures:
        lines.append("  No failures to rank.")
    for failure in localization.failures:
        lines.append(f"  {failure.failure_id}")
        locations = {
            ref.id: f"{ref.source} {ref.location}" if ref.source != "git" else ref.location
            for ref in failure.evidence
        }
        for index, suspect in enumerate(failure.suspects, 1):
            span = ""
            if suspect.start_line:
                span = f":{suspect.start_line}"
                if suspect.end_line and suspect.end_line != suspect.start_line:
                    span += f"-{suspect.end_line}"
            lines.append(f"    {index}. {suspect.path}{span} ({suspect.score} points)")
            for reason in suspect.contributions:
                evidence = "; ".join(f"{locations[identifier]} [{identifier}]" for identifier in reason.evidence_ids)
                lines.append(f"       +{reason.points} {reason.reason} ({evidence})")
        lines.extend(f"    {note}" for note in failure.diagnostics)
        bundle = failure.context
        if bundle.omitted_items or bundle.truncated_items:
            lines.append(f"    Context limit: {bundle.omitted_items} items omitted, {bundle.truncated_items} shortened.")
    if localization.omitted_failures:
        lines.append(f"  {localization.omitted_failures} additional failures reached the ranking limit.")
    return lines


def _repository_text(context: RepositoryContext) -> list[str]:
    revision, comparison = context.revision, context.comparison
    selected = revision.selected or "unavailable"
    lines = ["Repository context", f"  Revision: {selected} ({revision.selection or 'unknown'}, {revision.status})"]
    if revision.observed:
        lines.extend(f"  Tested commit (log line {fact.line}): {fact.value}" for fact in revision.observed)
    if comparison.parents:
        lines.append(f"  Parents: {', '.join(comparison.parents)}")
    if comparison.pr_base:
        lines.append(f"  PR base: {comparison.pr_base}")
    lines.append(f"  Comparison base: {comparison.base or 'unavailable'} ({comparison.selection or 'unknown'})")
    for mapping in context.mappings:
        location = f":{mapping.observed_line}" if mapping.observed_line is not None else ""
        detail = f" ({mapping.issue})" if mapping.issue else ""
        lines.append(f"  {mapping.failure_id} {mapping.kind}: {mapping.path or mapping.observed_path}{location}{detail}")
    for change in context.changes:
        issue = f" ({change.issue})" if change.issue else ""
        lines.append(f"  {change.status}: {change.path}{issue}")
        for hunk in change.hunks:
            lines.append(f"  @@ -{hunk.old_start},{hunk.old_count} +{hunk.new_start},{hunk.new_count} @@")
            lines.extend(f"  {line}" for line in hunk.lines)
    for excerpt in context.excerpts:
        lines.append(f"  {excerpt.kind.title()} {excerpt.path}:{excerpt.start_line}-{excerpt.end_line}")
        lines.extend(f"    {line}" for line in excerpt.text.splitlines())
    for fact in context.environment.observed:
        lines.append(f"  Observed {fact.kind} (log line {fact.line}): {fact.value}")
    for fact in context.environment.declared:
        lines.append(f"  Declared {fact.kind} ({fact.path}:{fact.line}): {fact.value}")
    for difference in context.environment.differences:
        lines.append(f"  Environment: {difference}")
    if context.environment.missing:
        lines.append(f"  Environment evidence missing: {', '.join(context.environment.missing)}")
    lines.extend(f"  Note: {diagnostic}" for diagnostic in context.diagnostics)
    return lines


def _text(record: Analysis) -> str:
    lines = [
        f"Analysis: {record.completeness}",
        f"Job: {record.job or 'unknown'} ({record.job_outcome})",
        f"Test outcome: {record.test_outcome}",
    ]
    for step in record.steps:
        if step.exit_code is not None:
            lines.append(f"Step: {step.name or 'unknown'} (exit {step.exit_code})")
    for failure in record.failures:
        label = failure.test_id or failure.case_name or "unknown location"
        lines.append(f"{failure.id} [{failure.category}] {label}")
        if failure.exception or failure.message:
            lines.append("  " + ": ".join(part for part in (failure.exception, failure.message) if part))
        if failure.assertion:
            ref = failure.assertion
            lines.append(f"  Assertion ({ref.source} {ref.location}): {ref.excerpt}")
        for observation in failure.observations:
            locations = ", ".join(f"{ref.source} {ref.location}" for ref in observation.evidence)
            lines.append(f"  Evidence: {locations}")
        lines.append(f"  Diagnosis: {failure.diagnosis}")
    lines.extend(f"Note: {diagnostic}" for diagnostic in record.diagnostics)
    if record.localization is not None:
        lines.extend(_localization_text(record.localization))
    if record.hypotheses is not None:
        lines.extend(_hypotheses_text(record.hypotheses, record.localization))
    if record.repository is not None:
        lines.extend(_repository_text(record.repository))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ci-debug", description="Find failure evidence in a saved CI log.")
    commands = parser.add_subparsers(dest="command", required=True)
    analyze_command = commands.add_parser("analyze", help="Analyze a saved GitHub Actions or pytest log.")
    analyze_command.add_argument("--log", type=Path, required=True, help="Path to the saved log.")
    analyze_command.add_argument("--report", type=Path, help="Optional pytest JUnit XML report.")
    analyze_command.add_argument("--repo", type=Path, help="Inspect commits in this local Git repository.")
    analyze_command.add_argument("--revision", help="Investigated commit or ref. Requires --repo.")
    analyze_command.add_argument("--base", help="Comparison commit or ref. Requires --repo.")
    analyze_command.add_argument("--hypothesize", choices=("scripted", "openai"), help="Opt in to generating hypotheses.")
    analyze_command.add_argument("--model", help="OpenAI model ID for remote hypothesis generation.")
    analyze_command.add_argument("--format", choices=("text", "json"), default="text")
    add_plan_options(analyze_command)
    resume_command = commands.add_parser("plan", help="Inspect an existing dry-run experiment checkpoint.")
    resume_command.add_argument("--state", type=Path, required=True, help="Path to the experiment checkpoint.")
    resume_command.add_argument("--format", choices=("text", "json"), default="text")
    add_run_command(commands)
    add_investigation_commands(commands)
    add_patch_command(commands)
    add_validation_command(commands)
    add_github_commands(commands)
    add_dashboard_command(commands)
    args = parser.parse_args(argv)
    if args.command in {"github-serve", "github-worker", "github-report", "dashboard"}:
        try:
            if args.command == "dashboard":
                return serve_dashboard(args)
            return github_command(args)
        except ValueError as error:
            print(f"ci-debug: {error}", file=sys.stderr)
            return 2
    if args.command in {"investigate", "report", "propose-patch", "validate"}:
        try:
            if args.command == "propose-patch":
                return patch_command(args)
            if args.command == "validate":
                return validation_command(args)
            return investigation_command(args)
        except (CheckpointError, ValueError) as error:
            print(f"ci-debug: {error}", file=sys.stderr)
            return 2
    if args.command == "run-plan":
        try:
            return execute_run_command(args)
        except (CheckpointError, ValueError) as error:
            print(f"ci-debug: {error}", file=sys.stderr)
            return 2
    if args.command == "plan":
        try:
            return inspect_plan(args.state, args.format)
        except CheckpointError as error:
            print(f"ci-debug: {error}", file=sys.stderr)
            return 2
    if args.model is not None and args.hypothesize != "openai":
        analyze_command.error("--model requires --hypothesize openai")
    try:
        plan_options = read_plan_options(args)
    except ValueError as error:
        print(f"ci-debug: {error}", file=sys.stderr)
        return 2
    try:
        record = analyze(args.log, args.report, repo=args.repo, revision=args.revision, base=args.base)
    except InputError as error:
        print(f"ci-debug: {error}", file=sys.stderr)
        return 2
    if args.hypothesize is not None:
        record.hypotheses = run_hypotheses(record, args.hypothesize, args.model)
        if any(failure.status in {"blocked", "unavailable"} for failure in record.hypotheses.failures):
            record.completeness = "partial"
    plan, progress = None, None
    if args.plan:
        try:
            plan, progress = prepare_plan(record, plan_options, args.plan_state)
        except CheckpointError as error:
            print(f"ci-debug: {error}", file=sys.stderr)
            return 2
        if plan.status == "blocked":
            record.completeness = "partial"
    if args.format == "json":
        excluded = {field for field in ("repository", "localization", "hypotheses") if getattr(record, field) is None}
        payload = record.model_dump(mode="json", exclude=excluded)
        if plan is not None:
            payload.update(plan_payload(plan, progress))
        print(json.dumps(payload, indent=2))
    else:
        print(_text(record))
        if plan is not None:
            print(plan_text(plan, progress))
    return int(record.completeness == "partial")
