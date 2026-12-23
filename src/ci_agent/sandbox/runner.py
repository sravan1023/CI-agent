"""Run approved actions and classify container evidence conservatively."""

import hashlib
import io
import json
import re
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, ValidationError

from ci_agent.analysis import _failure_records
from ci_agent.investigation.models import StrictRecord
from ci_agent.investigation.plan_models import ExperimentPlan
from ci_agent.investigation.plan_state import CheckpointError, PlanProgress, PlanStore
from ci_agent.investigation.planner import stable_id
from ci_agent.parsers.pytest_log import parse_log
from ci_agent.redaction import clean
from ci_agent.sandbox.actions import RunnerProfile, TestInvocation
from ci_agent.sandbox.docker_backend import DockerBackend, DockerError, DockerOutput
from ci_agent.sandbox.results import ExperimentResult, FailureMatch, TestObservation
from ci_agent.sandbox.snapshot import SnapshotError, seed_archive, selectors

IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}\Z")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)", re.S)


class ImageBinding(StrictRecord):
    runtime: str
    dependencies: str
    image_id: str


class RunReport(StrictRecord):
    plan_id: str
    progress: PlanProgress
    results: list[ExperimentResult]
    blocked_reason: str | None = None
    prerequisite_failure: bool = False


class _Telemetry(StrictRecord):
    exit_code: int
    collected: list[str] = Field(max_length=384)
    started: list[str] = Field(max_length=384)
    observations: list[TestObservation] = Field(max_length=384)
    truncated: bool


def _scrub(text: str) -> str:
    return clean(_PEM.sub("[REDACTED]", text))


def _container_output(result: ExperimentResult, output: DockerOutput, marker: str) -> tuple[str, list[str]]:
    stdout = output.stdout.decode("utf-8", errors="replace")
    log_lines = []
    reports = []
    for line in stdout.splitlines():
        if line.startswith(marker):
            reports.append(line.removeprefix(marker))
        else:
            log_lines.append(line)
    log = _scrub("\n".join(log_lines))
    result.exit_code = output.code
    result.log_excerpt = log[:16000]
    result.output_truncated = output.truncated or len(log) > 16000
    return log, reports


def _record_result(result: ExperimentResult, action: TestInvocation, output: DockerOutput, marker: str) -> None:
    log, reports = _container_output(result, output, marker)
    if output.timed_out:
        result.status, result.diagnostic = "timed_out", "The container exceeded its execution deadline."
        return
    if output.truncated or len(reports) != 1:
        if not output.truncated and (
            output.code in {125, 126, 127}
            or b"can't open file '/opt/ci-runner/runner.py'" in output.stderr
        ):
            result.prerequisite_failure = True
            result.diagnostic = "The approved image could not start the test runner."
            return
        result.diagnostic = (
            "Container output exceeded the capture limit." if output.truncated
            else "Docker did not return one verifiable pytest result."
        )
        return
    try:
        report = json.loads(reports[0])
        if isinstance(report, dict) and report.get("runner_error") is True:
            result.prerequisite_failure = True
            result.diagnostic = "The image could not initialize pytest or stage the snapshot."
            return
        if isinstance(report, dict) and report.get("truncated") is True:
            result.output_truncated = True
            result.diagnostic = "Pytest telemetry exceeded the capture limit."
            return
        telemetry = _Telemetry.model_validate(report)
    except (ValueError, RecursionError):
        result.diagnostic = "The snapshot or pytest runner did not return valid telemetry."
        return
    result.collected = [_scrub(node) for node in telemetry.collected]
    result.started = [_scrub(node) for node in telemetry.started]
    result.observations = [
        event.model_copy(update={
            "node_id": _scrub(event.node_id), "reason": _scrub(event.reason) if event.reason else None,
        }) for event in telemetry.observations
    ]
    if telemetry.exit_code != output.code:
        result.diagnostic = "The runner exit code disagrees with pytest telemetry."
        return
    failures = _failure_records(parse_log(log).findings)
    result.failure_matches = [
        FailureMatch(node_id=failure.test_id, stage=failure.stage, signature=failure.signature) for failure in failures
    ]
    collection_failure = any(item.stage == "collection" and item.outcome == "failed" for item in telemetry.observations)
    # For an exact node selector, a collection error can also leave pytest with no collector for that node.
    if output.code in {2, 4} and collection_failure:
        result.failure_signatures = [failure.signature for failure in failures if failure.stage == "collection"]
        if result.failure_signatures:
            result.status = "failed"
            return
    if not telemetry.collected or not telemetry.started:
        result.diagnostic = "The runner did not collect and start the requested tests."
        return
    if action.selection.kind in {"test", "ordered"} and (
        telemetry.collected != result.selected or telemetry.started != result.selected
    ):
        result.diagnostic = "The observed test selection or execution order differs from the plan."
        return
    if action.selection.kind == "file" and not all(
        node.startswith(action.selection.path + "::") for node in telemetry.collected
    ):
        result.diagnostic = "Pytest collected tests outside the selected file."
        return
    if telemetry.collected != telemetry.started:
        result.diagnostic = "Some collected tests did not start in the recorded order."
        return
    if output.code == 1 and any(item.outcome == "failed" for item in telemetry.observations):
        result.status = "failed"
        result.failure_signatures = [failure.signature for failure in failures]
        if not result.failure_signatures:
            result.diagnostic = "Pytest reported a failure without a matching parsed failure signature."
        return
    completed = [item.node_id for item in telemetry.observations if item.stage == "call" and item.outcome == "passed"]
    if output.code == 0 and completed == telemetry.started and all(
        item.outcome == "passed" for item in telemetry.observations
    ):
        result.status = "passed"
    else:
        result.diagnostic = "The outcome includes skipped, incomplete, or inconsistent tests."


def _record_tool(result: ExperimentResult, output: DockerOutput, marker: str, tool: str) -> None:
    log, reports = _container_output(result, output, marker)
    if output.timed_out:
        result.status, result.diagnostic = "timed_out", "The container exceeded its execution deadline."
        return
    try:
        report = json.loads(reports[0]) if len(reports) == 1 and not result.output_truncated else None
    except (ValueError, RecursionError):
        report = None
    if report != {"tool": tool, "exit_code": output.code} or output.code not in {0, 1}:
        result.prerequisite_failure = True
        result.diagnostic = "The approved image did not complete the requested validation tool."
        return
    if output.code == 0:
        result.status = "passed"
        return
    for line in log.splitlines():
        diagnostic = re.fullmatch(r"([^:]+):\d+(?::\d+)?:\s+(.+)", line)
        if diagnostic and not diagnostic[2].startswith("note:"):
            result.tool_findings.append(f"{diagnostic[1]} {diagnostic[2]}")
    if result.tool_findings:
        result.status = "failed"
    else:
        result.diagnostic = "The validation tool reported failure without comparable diagnostics."


def _validate_plan(plan: ExperimentPlan) -> None:
    original = dict(
        revision=plan.investigated_revision, budgets=plan.budgets.model_dump(mode="json"),
        actions=[action.model_dump(mode="json") for action in plan.actions],
        profiles=[profile.model_dump(mode="json") for profile in plan.profiles],
        comparisons=[comparison.model_dump(mode="json") for comparison in plan.comparisons],
        hunks=[hunk.model_dump(mode="json") for hunk in plan.hunks],
    )
    if plan.id != stable_id("plan", original) or plan.status != "ready":
        raise SnapshotError("The saved checkpoint does not contain an intact, ready experiment plan.")
    if len({action.id for action in plan.actions}) != len(plan.actions):
        raise SnapshotError("The saved plan contains duplicate action identities.")
    for index, action in enumerate(plan.actions, 1):
        if action.ordinal != index or (action.role == "hunk_reversal") != (action.hunk_id is not None):
            raise SnapshotError("The saved plan contains inconsistent action ordering or hunk roles.")
        selectors(action)


def _bindings(items: list[ImageBinding]) -> dict[tuple[str, str], str]:
    registry = {}
    for item in items:
        key = (item.runtime, item.dependencies)
        if not IMAGE_ID.fullmatch(item.image_id) or key in registry:
            raise ValueError("Each runner profile needs a unique runtime/dependency binding to a local SHA-256 image ID.")
        registry[key] = item.image_id
    return registry


def _execute(
    backend: DockerBackend, action: TestInvocation, profile: RunnerProfile, image: str, invocation: int,
    timeout: int, archive: bytes, omitted: int, *,
    tool: Literal["lint", "typecheck"] | None = None, source_path: str | None = None,
) -> ExperimentResult:
    nonce = uuid4().hex
    container = "ci-agent-" + nonce
    marker = f"CI_AGENT_RESULT_{nonce}:"
    result = ExperimentResult(
        action_id=action.id, invocation=invocation, revision=action.revision, profile_id=profile.id,
        image_id=image, role=action.role, hunk_id=action.hunk_id, status="blocked", duration_seconds=0.0,
        selected=selectors(action), omitted_files=omitted,
    )
    result.snapshot_digest = hashlib.sha256(archive).hexdigest()
    selected_paths = {value.partition("::")[0] for value in result.selected}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as snapshot:
        for member in snapshot:
            if member.name in selected_paths:
                with snapshot.extractfile(member) as source:
                    result.test_sources[member.name] = hashlib.sha256(source.read()).hexdigest()
    start = time.monotonic()
    try:
        arguments = result.selected if tool is None else ["--ci-" + tool, source_path]
        output = backend.execute(container, image, marker, arguments, archive, timeout, profile.settings)
        if tool is None:
            _record_result(result, action, output, marker)
        else:
            _record_tool(result, output, marker, "--ci-" + tool)
    except KeyboardInterrupt:
        result.status, result.diagnostic = "interrupted", "The container run was cancelled."
    except subprocess.TimeoutExpired:
        result.status, result.diagnostic = "timed_out", "The Docker client exceeded its deadline."
    except (DockerError, OSError):
        result.prerequisite_failure = True
        result.diagnostic = "The Docker client could not run the prepared container."
    finally:
        result.duration_seconds = round(time.monotonic() - start, 3)
        result.cleanup_complete = backend.cleanup(container)
        if not result.cleanup_complete:
            if result.status not in {"timed_out", "interrupted"}:
                result.status = "blocked"
            result.diagnostic = f"Docker cleanup could not be verified for {container}."
    return result


def run_checkpoint(
    store: PlanStore, repo: Path, backend: DockerBackend, images: list[ImageBinding], *, retry: str | None = None,
) -> RunReport:
    plan, progress = store.inspect()
    blocked = None
    prerequisite_failure = False
    try:
        _validate_plan(plan)
        registry = _bindings(images)
        profiles = {profile.id: profile for profile in plan.profiles}
        hunks = {hunk.id: hunk for hunk in plan.hunks}
        actions = {action.id: action for action in plan.actions}
        while retry or progress.next_action:
            if retry and retry not in progress.interrupted:
                raise CheckpointError("Only an interrupted action from this checkpoint can be retried.")
            action = actions[retry or progress.next_action]
            profile = profiles.get(action.profile_id)
            if profile is None or profile.settings not in {"default", "feature-enabled"}:
                raise DockerError("The action requires an unavailable runner profile or settings preset.")
            image = registry.get((profile.runtime, profile.dependencies))
            if image is None:
                raise DockerError("The action requires a runtime and dependency profile without an approved image.")
            backend.check_image(image)
            archive, omitted = seed_archive(repo, action, hunks.get(action.hunk_id))
            attempt = store.reserve_next(expected_action=action.id, retry=retry)
            retry = None
            result = _execute(backend, action, profile, image, attempt.invocation, attempt.timeout_seconds, archive, omitted)
            interrupted = result.status in {"interrupted", "timed_out"}
            progress = store.finish(attempt.invocation, "interrupted" if interrupted else "completed", result)
            if interrupted or result.status == "blocked":
                blocked = result.diagnostic
                prerequisite_failure = result.prerequisite_failure
                break
    except (SnapshotError, DockerError) as error:
        blocked = str(error)
        prerequisite_failure = True
    except (CheckpointError, ValueError) as error:
        blocked = str(error)
    except KeyboardInterrupt:
        blocked = "Run cancelled before the next container started."
    _, progress, results = store.report()
    return RunReport(plan_id=plan.id, progress=progress, results=results, prerequisite_failure=prerequisite_failure, blocked_reason=blocked or (
        progress.stop_reason if progress.pending or progress.interrupted or progress.in_progress else None
    ))
