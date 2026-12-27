"""Bind GitHub evidence to approved source and reuse the local engine."""

import html
import re
import tempfile
from pathlib import Path
from threading import Event

from ci_agent.analysis import InputError, analyze_evidence
from ci_agent.integrations.github.models import JobReport, RepositoryPolicy
from ci_agent.integrations.github.store import Work
from ci_agent.investigation.capture import capture_case
from ci_agent.investigation.evaluate import evaluate
from ci_agent.investigation.hypotheses import run_hypotheses
from ci_agent.investigation.plan_state import CheckpointError, PlanStore
from ci_agent.investigation.planner import build_plan
from ci_agent.patches.generate import propose_patch, with_candidate_reviews
from ci_agent.redaction import clean
from ci_agent.repository.environment import observe_run
from ci_agent.repository.git_objects import GitError, GitObjects
from ci_agent.sandbox.actions import DEFAULT_PROFILE
from ci_agent.sandbox.docker_backend import DockerBackend, DockerError
from ci_agent.sandbox.runner import ImageBinding, run_checkpoint
from ci_agent.validation.run import validate_candidate


def _bind(report: JobReport, work: Work, policy: RepositoryPolicy, log: bytes) -> Path | None:
    run, job = work.job.run, work.job.job
    facts, _ = observe_run(log.decode("utf-8", errors="replace"))
    observed = {fact.value for fact in facts if fact.kind == "tested_revision"}
    if len(observed) != 1:
        report.diagnostics.append("The tested commit is missing or ambiguous in the job log.")
        return None
    revision = report.tested_sha = observed.pop()
    pull_heads = {
        item.head.sha for item in run.pull_requests
        if item.head.repo and item.head.repo.id == policy.repository_id
        and item.base.repo and item.base.repo.id == policy.repository_id
    }
    foreign_pr = any(not item.head.repo or item.head.repo.id != policy.repository_id for item in run.pull_requests)
    if run.event == "pull_request" and run.head_sha == revision and len(pull_heads) == 1:
        report.head_sha = next(iter(pull_heads))
    if (
        run.event not in {"push", "pull_request"} or run.head_sha is None or run.head_repository is None
        or run.head_repository.id != policy.repository_id or revision not in policy.approved_revisions
        or (run.event == "pull_request" and foreign_pr)
        or (job.head_sha is not None and job.head_sha not in {revision, run.head_sha, report.head_sha})
        or (run.event == "push" and run.head_sha != revision)
    ):
        report.diagnostics.append("Source policy limited this job to local log and report analysis.")
        return None
    try:
        if policy.checkout is None:
            raise GitError("Missing managed checkout.")
        repo = policy.checkout.resolve()
        git = GitObjects(repo)
        if git.resolve(revision) != revision:
            raise GitError("Unexpected commit resolution.")
        parents = git.parents(revision)
    except (GitError, OSError, RuntimeError):
        report.diagnostics.append("The exact tested revision is unavailable in the managed checkout.")
        return None
    if revision == report.head_sha:
        report.revision_kind = "head"
    elif run.event == "pull_request" and len(parents) >= 2 and report.head_sha in parents[1:]:
        report.revision_kind = "merge"
    else:
        report.diagnostics.append("The tested checkout could not be linked to the authenticated run head.")
        return None
    report.approved = True
    associated = {
        candidate.number for candidate in run.pull_requests
        if candidate.base.repo and candidate.base.repo.id == policy.repository_id
        and candidate.head.repo and candidate.head.repo.id == policy.repository_id and candidate.head.sha == report.head_sha
    }
    if len(associated) == 1 and len(run.pull_requests) == 1:
        report.pull_request = next(iter(associated))
    else:
        report.diagnostics.append("No single pull request could be linked to this run attempt.")
    return repo


def _local_engine(report, analysis, policy, repo, checkpoint, cancel, *, recovered):
    repository = analysis.repository
    if not repository or repository.revision.status not in {"matched", "explicit"}:
        report.approved = False
        report.diagnostics.append("The engine could not bind its snapshot to the tested revision.")
        return
    if not repository.comparison.base:
        report.diagnostics.append("Comparison history is unavailable for the tested revision.")
        return
    if repository.comparison.base not in policy.approved_revisions:
        report.diagnostics.append("The comparison revision is outside the approved source set.")
        return
    if not policy.image or cancel.is_set():
        report.diagnostics.append("An approved local runner image or active worker is unavailable.")
        return
    provider = "openai" if policy.openai_model else "scripted"
    store = PlanStore(checkpoint)
    try:
        saved = store.investigation()
    except CheckpointError:
        analysis.hypotheses = run_hypotheses(analysis, provider, policy.openai_model)
        plan = build_plan(analysis)
        store.save(plan, capture_case(analysis, plan))
        saved = store.investigation()
    plan = saved.plan
    approved = set(policy.approved_revisions)
    if (
        plan.investigated_revision != report.tested_sha or any(action.revision not in approved for action in plan.actions)
        or any(hunk.base not in approved or hunk.revision not in approved for hunk in plan.hunks)
    ):
        report.diagnostics.append("The saved experiment plan references a revision outside the approved source set.")
        return
    retry = None
    if recovered and saved.progress.in_progress:
        retry = saved.progress.in_progress
        store.finish(saved.progress.invocations_used, "interrupted")
    elif recovered and saved.progress.interrupted:
        retry = saved.progress.interrupted[-1]
    assessment = saved.assessment
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    try:
        with tempfile.TemporaryDirectory(prefix="github-docker-", dir=checkpoint.parent) as config:
            backend = DockerBackend(Path(config), cancel=cancel)
            if not cancel.is_set() and plan.status == "ready" and (saved.progress.next_action or retry):
                result = run_checkpoint(store, repo, backend, [ImageBinding(
                    runtime=DEFAULT_PROFILE.runtime, dependencies=DEFAULT_PROFILE.dependencies, image_id=policy.image,
                )], retry=retry)
                saved = store.investigation()
                assessment = evaluate(saved, stop_reason=result.blocked_reason, prerequisite_failure=result.prerequisite_failure)
            assessment = assessment or evaluate(saved)
            store.save_assessment(assessment, saved.evidence_revision)
            for failure in assessment.failures:
                if cancel.is_set() or failure.diagnosis != "confirmed":
                    continue
                proposal = propose_patch(store, repo, failure.failure_id, provider_name=provider, model=policy.openai_model)
                if proposal.candidate is None:
                    report.diagnostics.append(f"{failure.failure_id} patch {proposal.status}. {proposal.reason}")
                    continue
                candidate_id = proposal.candidate.id
                existing = next((item for item in store.validation_reports() if item.candidate_id == candidate_id), None)
                if recovered and existing and not existing.finished:
                    store.recover_validation(candidate_id)
                if not cancel.is_set() and (existing is None or not existing.finished):
                    validate_candidate(store, repo, candidate_id, policy.image, backend=backend)
    except (OSError, CheckpointError, DockerError) as error:
        report.diagnostics.append("Local execution was incomplete. " + (str(error) if isinstance(error, (CheckpointError, DockerError)) else "Runner configuration was unavailable."))
    saved = store.investigation()
    assessment = saved.assessment or evaluate(saved)
    report.investigation = with_candidate_reviews(
        assessment, store.candidates(saved.evidence_revision), store.validation_reports(),
    ).model_dump(mode="json")


def investigate(work: Work, policy: RepositoryPolicy, client, checkpoint: Path, cancel: Event) -> JobReport:
    key, run, job = work.repo, work.job.run, work.job.job
    report = JobReport(
        repository_id=key.repository_id, repository=policy.full_name, run_id=key.run_id, attempt=key.attempt,
        job_id=job.id, job_name=job.name, branch=run.head_branch, head_sha=run.head_sha, steps=job.steps,
    )
    log, junit, notes = client.inputs(key, policy.full_name, job)
    report.log_available, report.junit_available = bool(log), junit is not None
    report.diagnostics.extend(notes)
    if not log:
        report.diagnostics.append("The failed job has no readable log.")
        if junit is not None:
            analysis = analyze_evidence(b"Job conclusion: failure\n", junit)
            report.analysis = analysis.model_dump(mode="json", exclude_none=True)
            report.diagnostics.extend(analysis.diagnostics)
    else:
        # Keep the raw inputs in memory. Existing parsers redact their evidence fields.
        log = clean(log.decode("utf-8-sig", errors="replace")).encode("utf-8")
        repo = _bind(report, work, policy, log)
        try:
            analysis = analyze_evidence(log, junit, repo=repo, revision=report.tested_sha if repo else None)
            if repo and not cancel.is_set():
                _local_engine(report, analysis, policy, repo, checkpoint, cancel, recovered=work.attempts > 1)
            report.analysis = analysis.model_dump(mode="json", exclude_none=True)
            report.diagnostics.extend(analysis.diagnostics)
            if report.investigation and analysis.completeness == "complete" and not notes and not report.investigation["prerequisite_failure"]:
                report.completeness = "complete"
        except InputError:
            report.diagnostics.append("The failed job log could not be parsed.")
    report.preview = summary(report)
    return report


def _inert(value: str, limit: int = 320) -> str:
    line = " ".join(clean(value).split())[:limit]
    escaped = re.sub(r"([\\`*_{}\[\]()#!|~])", r"\\\1", html.escape(line))
    return escaped.replace("@", "&#64;")


def summary(report: JobReport) -> str:
    url = f"https://github.com/{report.repository}/actions/runs/{report.run_id}/job/{report.job_id}"
    lines = [
        "### CI investigation", "",
        f"[GitHub Actions job]({url}) | attempt {report.attempt} | {_inert(report.job_name)}",
        f"Tested commit `{report.tested_sha or 'unresolved'}` | {report.completeness}", "",
    ]
    findings = {item["failure_id"]: item for item in (report.investigation or {}).get("failures", [])}
    failures = (report.analysis or {}).get("failures", [])
    if not failures:
        lines.append("No individual test failure could be identified from the available evidence.")
    for item in failures:
        identifier = item["id"]
        decision = findings.get(identifier, {})
        name = item.get("test_id") or item.get("case_name") or identifier
        diagnosis, fix = decision.get("diagnosis", "unresolved"), decision.get("fix_status", "none")
        lines.append(f"- **{_inert(identifier)}** {_inert(name)} | diagnosis **{diagnosis}** | fix **{fix}**")
        cause = decision.get("cause")
        if cause:
            controls = ", ".join(_inert(value) for value in cause["evidence_ids"])
            lines.append(f"  {_inert(cause['path'])}:{cause['start_line']}-{cause['end_line']} | controls {controls}.")
        evidence = item.get("assertion")
        if evidence:
            lines.append(f"  {_inert(evidence['location'])} | {_inert(evidence['excerpt'], 180)}")
        elif decision.get("reason"):
            lines.append(f"  {_inert(decision['reason'])}")
        candidate = decision.get("candidate") or {}
        checked = next((entry for entry in (report.investigation or {}).get("validations", []) if (
            entry["candidate_id"] == candidate.get("id")
        )), None)
        if checked:
            recovered = {True: "yes", False: "no", None: "undetermined"}[checked["target_recovered"]]
            lines.append(f"  Target recovered {recovered}. {_inert(checked['reason'])}")
    if report.diagnostics:
        lines.extend(["", *[f"- {_inert(note)}" for note in dict.fromkeys(report.diagnostics)]])
    return "\n".join(lines)
