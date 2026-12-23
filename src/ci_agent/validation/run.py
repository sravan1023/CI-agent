"""Replay checks against clean baseline and candidate snapshots in disposable containers."""

import math
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from ci_agent.investigation.plan_models import Allowance
from ci_agent.investigation.plan_state import CheckpointError, PlanStore
from ci_agent.investigation.planner import stable_id
from ci_agent.patches.diff import PatchPolicyError, apply_candidate
from ci_agent.patches.generate import confirmed_decision, confirmed_source
from ci_agent.repository.git_objects import GitError
from ci_agent.sandbox.actions import FileSelection, SuiteSelection, TestInvocation, TestSelection
from ci_agent.sandbox.docker_backend import DockerBackend, DockerError
from ci_agent.sandbox.runner import IMAGE_ID, _execute, _validate_plan
from ci_agent.sandbox.snapshot import SnapshotError, SourceReplacement, seed_archive, selectors
from ci_agent.validation.evaluate import check_status, decide
from ci_agent.validation.models import ValidationCheck, ValidationReport


def _checks(target: str, source_path: str) -> list[ValidationCheck]:
    checks = []
    for side in ("baseline", "candidate"):
        checks.extend([
            ValidationCheck(kind="target", side=side, selection=TestSelection(node_id=target)),
            ValidationCheck(kind="related", side=side, selection=FileSelection(path=target.partition("::")[0])),
            ValidationCheck(kind="suite", side=side, selection=SuiteSelection()),
            ValidationCheck(kind="lint", side=side, source_path=source_path),
            ValidationCheck(kind="typecheck", side=side, source_path=source_path),
        ])
    return checks


def _action(report: ValidationReport, check: ValidationCheck, ordinal: int, timeout: int) -> TestInvocation:
    return TestInvocation(
        id=stable_id("action", {"validation": report.id, "check": check.kind, "side": check.side}),
        role={"target": "baseline", "related": "file_control"}.get(check.kind, "suite_control"),
        ordinal=ordinal, revision=report.base_revision, profile_id=report.profile.id,
        selection=check.selection or SuiteSelection(), timeout_seconds=timeout, expected="observe",
    )


def _execute_checks(store, report, backend, snapshots, deadline) -> None:
    for ordinal, check in enumerate(report.checks, 1):
        remaining = math.floor(deadline - time.monotonic())
        if remaining < 1:
            report.stop_reason = "The validation time budget expired."
            return
        if check.side == "candidate" and check.kind == "target":
            candidate, _ = store.load_candidate_patch(report.candidate_id)
            if candidate.patch_digest != report.patch_digest:
                raise CheckpointError("The approved artifact changed during validation.")
        timeout = min(120, remaining)
        action = _action(report, check, ordinal, timeout)
        archive, omitted = snapshots[check.side]
        check.status = "running"
        store.save_validation(report)
        observation = _execute(
            backend, action, report.profile, report.image_id, ordinal, timeout, archive, omitted,
            tool=check.kind if check.selection is None else None, source_path=check.source_path,
        )
        check.observation = observation
        check.status = check_status(observation)
        check.reason = observation.diagnostic
        store.save_validation(report)
        if check.status == "interrupted" or not observation.cleanup_complete:
            report.stop_reason = check.reason or "Validation could not continue after a container interruption."
            return


def validate_candidate(
    store: PlanStore, repo: Path, candidate_id: str, image: str, *,
    max_runs: int | None = None, max_seconds: int | None = None, backend: DockerBackend | None = None,
) -> ValidationReport:
    if not IMAGE_ID.fullmatch(image):
        raise ValueError("Validation requires the approved local SHA-256 runner image ID.")
    record = store.investigation()
    candidate, evidence_revision = store.candidate_record(candidate_id)
    budget = record.plan.budgets.validation
    budget = Allowance(
        invocations=budget.invocations if max_runs is None else max_runs,
        elapsed_seconds=budget.elapsed_seconds if max_seconds is None else max_seconds, refinements=0,
    )
    saved = next((
        item for item in record.assessment.failures if item.failure_id == candidate.failure_id
    ), None) if record.assessment else None
    target = saved.test_id if saved else None
    control = next((item for item in saved.evidence if item.id == saved.cause.evidence_ids[0]), None) if (
        saved and saved.cause and saved.cause.evidence_ids
    ) else None
    profile = next((item for item in record.plan.profiles if item.id == control.profile_id), None) if control else None
    report = ValidationReport(
        id="validation-" + uuid4().hex[:24], candidate_id=candidate.id, failure_id=candidate.failure_id,
        base_revision=candidate.base_revision, patch_digest=candidate.patch_digest, evidence_revision=evidence_revision,
        image_id=image, profile=profile, target=target, original_signature=saved.signature if saved else None,
        max_runs=budget.invocations, max_seconds=budget.elapsed_seconds, checks=_checks(target, candidate.path) if target else [],
    )
    store.start_validation(report)
    deadline = time.monotonic() + report.max_seconds
    artifact_invalid = False
    try:
        current, patch = store.load_candidate_patch(candidate.id)
        if current != candidate or record.evidence_revision != evidence_revision:
            raise CheckpointError("The candidate no longer matches the current investigation evidence.")
        _validate_plan(record.plan)
        decision = confirmed_decision(record, candidate.failure_id)
        if not target or not profile or not control or control.revision != candidate.base_revision:
            raise SnapshotError("The verified target or baseline runner profile is unavailable.")
        if len(report.checks) > report.max_runs or not report.max_seconds:
            raise SnapshotError(f"The validation budget must cover {len(report.checks)} invocations and a positive time limit.")
        target_action = _action(report, report.checks[0], 1, 1)
        selectors(target_action)
        original, _, blob, scope = confirmed_source(record, decision, repo)
        if blob != candidate.base_blob:
            raise SnapshotError("The candidate source blob differs from the frozen revision.")
        applied = apply_candidate(original, patch, candidate.path, scope)
        snapshots = {
            "baseline": seed_archive(repo, target_action, None, require_python=True),
            "candidate": seed_archive(
                repo, target_action, None, require_python=True,
                replacement=SourceReplacement(candidate.path, blob, applied.content),
            ),
        }
        with ExitStack() as stack:
            if backend is None:
                config = stack.enter_context(tempfile.TemporaryDirectory(prefix="ci-validation-", dir=store.path.resolve().parent))
                backend = DockerBackend(Path(config))
            backend.check_image(image)
            _execute_checks(store, report, backend, snapshots, deadline)
    except CheckpointError as error:
        report.stop_reason = str(error)
        artifact_invalid = True
    except (PatchPolicyError, SnapshotError, GitError, DockerError) as error:
        report.stop_reason = str(error)
    except KeyboardInterrupt:
        report.stop_reason = "Validation was interrupted."
        for check in report.checks:
            if check.status == "running":
                check.status = "interrupted"
    except OSError:
        report.stop_reason = "The validation runner or committed source was unavailable."

    decide(report)
    if artifact_invalid:
        report.status, report.reason = "unverified", report.stop_reason
    try:
        store.save_validation(report)
    except CheckpointError as error:
        if report.status == "unverified":
            raise
        report.status, report.reason, report.stop_reason = "unverified", str(error), str(error)
        store.save_validation(report)
    return report
