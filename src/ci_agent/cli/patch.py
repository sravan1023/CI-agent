"""Request and review a candidate from a saved investigation."""

import argparse
import json
from pathlib import Path

from ci_agent.investigation.plan_state import PlanStore
from ci_agent.investigation.reporting import candidate_lines
from ci_agent.patches.generate import propose_patch


def add_patch_command(commands) -> None:
    command = commands.add_parser("propose-patch", help="Propose a candidate for a saved confirmed diagnosis.")
    command.add_argument("--state", required=True, type=Path, help="Path to the investigation checkpoint.")
    command.add_argument("--repo", required=True, type=Path, help="Local Git repository with the tested commit.")
    command.add_argument("--failure", help="Confirmed failure ID when the checkpoint has multiple confirmed failures.")
    command.add_argument("--provider", choices=("scripted", "openai"), default="scripted")
    command.add_argument("--model", help="OpenAI model ID for remote patch generation.")
    command.add_argument("--format", choices=("text", "json"), default="text")


def patch_command(args: argparse.Namespace) -> int:
    if args.model is not None and args.provider != "openai":
        raise ValueError("--model requires --provider openai")
    if args.provider == "openai" and not args.model:
        raise ValueError("--provider openai requires --model")
    report = propose_patch(
        PlanStore(args.state), args.repo, args.failure, provider_name=args.provider, model=args.model,
    )
    if args.format == "json":
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        lines = [f"Patch status {report.status}. {report.reason}"]
        if report.candidate:
            lines.extend(candidate_lines(report.candidate))
        print("\n".join(lines))
    return int(report.status != "candidate")
