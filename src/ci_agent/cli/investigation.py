"""Execute a prepared investigation or replay the saved decision."""

import argparse
import json
from pathlib import Path

from ci_agent.cli.run_plan import add_execution_options, run_saved_plan
from ci_agent.investigation.case import InvestigationReport
from ci_agent.investigation.evaluate import evaluate
from ci_agent.investigation.plan_state import CheckpointError, PlanStore
from ci_agent.investigation.reporting import render_report
from ci_agent.patches.generate import with_candidate_reviews


def add_investigation_commands(commands) -> None:
    investigate = commands.add_parser("investigate", help="Resume an approved plan and assess its observations.")
    add_execution_options(investigate)
    investigate.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    report = commands.add_parser("report", help="Read an investigation report from its checkpoint.")
    report.add_argument("investigation_id", nargs="?", help="Optional investigation ID to check against the checkpoint.")
    report.add_argument("--state", required=True, type=Path, help="Path to the investigation checkpoint.")
    report.add_argument("--format", choices=("text", "json", "markdown"), default="text")


def _print(report: InvestigationReport, output_format: str) -> int:
    if output_format == "json":
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        print(render_report(report, markdown=output_format == "markdown"))
    return int(report.prerequisite_failure or any(item.diagnosis != "confirmed" for item in report.failures))


def investigation_command(args: argparse.Namespace) -> int:
    store = PlanStore(args.state)
    record = store.investigation()
    if args.command == "report":
        if args.investigation_id and args.investigation_id != record.plan.id:
            raise CheckpointError("The requested investigation ID does not match this checkpoint.")
        report = record.assessment or evaluate(record)
        return _print(with_candidate_reviews(
            report, store.candidates(record.evidence_revision), store.validation_reports(),
        ), args.format)
    if (record.progress.next_action or args.retry) and record.plan.status == "ready":
        run = run_saved_plan(store, args)
        record = store.investigation()
        report = evaluate(record, stop_reason=run.blocked_reason, prerequisite_failure=run.prerequisite_failure)
    else:
        report = record.assessment or evaluate(record)
    store.save_assessment(report, record.evidence_revision)
    return _print(with_candidate_reviews(
        report, store.candidates(record.evidence_revision), store.validation_reports(),
    ), args.format)
