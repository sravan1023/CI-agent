"""Validate a saved candidate with a local, approved Docker image."""

import argparse
import json
from pathlib import Path

from ci_agent.investigation.plan_state import PlanStore
from ci_agent.investigation.reporting import validation_lines
from ci_agent.validation.run import validate_candidate


def add_validation_command(commands) -> None:
    command = commands.add_parser("validate", help="Run paired checks for a saved patch candidate.")
    command.add_argument("--state", required=True, type=Path, help="Path to the investigation checkpoint.")
    command.add_argument("--repo", required=True, type=Path, help="Local Git repository with the tested commit.")
    command.add_argument("--candidate", required=True, help="Approved candidate ID from propose-patch.")
    command.add_argument("--image", required=True, help="Approved local Linux validation image ID.")
    command.add_argument("--runs", type=int, help="Override the checkpoint validation invocation budget for this run.")
    command.add_argument("--seconds", type=int, help="Override the checkpoint validation time budget for this run.")
    command.add_argument("--format", choices=("text", "json", "markdown"), default="text")


def validation_command(args: argparse.Namespace) -> int:
    report = validate_candidate(
        PlanStore(args.state), args.repo, args.candidate, args.image, max_runs=args.runs, max_seconds=args.seconds,
    )
    if args.format == "json":
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        print("\n".join(validation_lines(report, markdown=args.format == "markdown")))
    return int(report.status != "verified")
