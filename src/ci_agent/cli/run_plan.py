"""Explicit entry point for a saved experiment plan."""

import argparse
import json
import tempfile
from pathlib import Path

from pydantic import TypeAdapter

from ci_agent.investigation.plan_state import PlanStore
from ci_agent.sandbox.actions import DEFAULT_PROFILE
from ci_agent.sandbox.docker_backend import DockerBackend, DockerError
from ci_agent.sandbox.runner import ImageBinding, RunReport, run_checkpoint


def add_execution_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--state", required=True, type=Path, help="Path to the experiment checkpoint.")
    command.add_argument("--repo", required=True, type=Path, help="Local repository containing the planned Git objects.")
    command.add_argument("--retry", help="Explicitly retry an interrupted action if the checkpoint budget permits.")
    images = command.add_mutually_exclusive_group(required=True)
    images.add_argument("--image", help="Approved local image ID for the default runtime and dependencies.")
    images.add_argument("--runner-images", type=Path, help="JSON file of runtime, dependencies, and local image ID bindings.")


def add_run_command(commands) -> None:
    command = commands.add_parser("run-plan", help="Run approved actions from a saved plan in local Docker.")
    add_execution_options(command)
    command.add_argument("--format", choices=("text", "json"), default="text")


def _images(args: argparse.Namespace) -> list[ImageBinding]:
    if args.image is not None:
        return [ImageBinding(runtime=DEFAULT_PROFILE.runtime, dependencies=DEFAULT_PROFILE.dependencies, image_id=args.image)]
    try:
        if not args.runner_images.is_file():
            raise ValueError
        with args.runner_images.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError
        images = TypeAdapter(list[ImageBinding]).validate_json(raw)
        if not 1 <= len(images) <= 32:
            raise ValueError
        return images
    except (OSError, ValueError):
        raise ValueError("Could not read a valid approved runner image binding list.") from None


def run_saved_plan(store: PlanStore, args: argparse.Namespace) -> RunReport:
    plan, progress, existing = store.report()
    images = _images(args)
    try:
        with tempfile.TemporaryDirectory(prefix="ci-docker-", dir=args.state.resolve().parent) as config:
            return run_checkpoint(store, args.repo, DockerBackend(Path(config)), images, retry=args.retry)
    except (DockerError, OSError) as error:
        return RunReport(
            plan_id=plan.id, progress=progress, results=existing,
            blocked_reason=str(error) if isinstance(error, DockerError) else "Could not prepare local Docker configuration.",
            prerequisite_failure=True,
        )


def execute_run_command(args: argparse.Namespace) -> int:
    report = run_saved_plan(PlanStore(args.state), args)
    if args.format == "json":
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        print(f"Experiment results for {report.plan_id}")
        for result in report.results:
            print(f"  {result.role} [{result.action_id}] {result.status} ({result.duration_seconds:g}s)")
            print(f"    Revision {result.revision} with {result.image_id}")
            if result.failure_signatures:
                print("    Failure signatures: " + ", ".join(result.failure_signatures))
            if result.diagnostic:
                print(f"    {result.diagnostic}")
        if report.blocked_reason:
            print(f"  Stopped: {report.blocked_reason}")
        print(f"  {report.progress.invocations_used} invocations used")
    return int(bool(report.blocked_reason) or any(
        result.status in {"blocked", "timed_out", "interrupted"} for result in report.results
    ))
