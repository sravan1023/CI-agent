"""Persist dry-run plans and budget reservations for a future runner."""

import hashlib
import math
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Literal, NamedTuple

from pydantic import Field, ValidationError

from ci_agent.investigation.case import CaseSummary, ConfirmedCause, InvestigationReport
from ci_agent.investigation.models import StrictRecord
from ci_agent.investigation.plan_models import ExperimentPlan
from ci_agent.patches.diff import MAX_DIFF_BYTES
from ci_agent.patches.models import PatchCandidate
from ci_agent.sandbox.actions import Identity
from ci_agent.sandbox.results import ExperimentResult
from ci_agent.validation.models import ValidationReport


class CheckpointError(ValueError):
    """The requested checkpoint operation is unavailable."""


class Attempt(StrictRecord):
    action_id: Identity
    invocation: Annotated[int, Field(ge=1)]
    timeout_seconds: Annotated[int, Field(ge=1, le=120)]
    status: Literal["started", "completed", "interrupted"] = "started"


class _Checkpoint(StrictRecord):
    version: Literal[1] = 1
    plan: ExperimentPlan
    attempts: list[Attempt] = Field(default_factory=list)
    results: list[ExperimentResult] = Field(default_factory=list)
    refinements: Annotated[int, Field(ge=0)] = 0
    started_at: float | None = None
    last_update: float | None = None
    case: CaseSummary | None = None
    evidence_revision: int = 0
    assessment_revision: int | None = None
    assessment: InvestigationReport | None = None
    patch_requests: int = 0
    patch_started_at: float | None = None


class PlanProgress(StrictRecord):
    plan_id: Identity
    completed: list[Identity]
    interrupted: list[Identity]
    in_progress: Identity | None
    pending: list[Identity]
    next_action: Identity | None
    invocations_used: int
    invocations_remaining: int
    elapsed_seconds: int
    seconds_remaining: int
    refinements_remaining: int
    stop_reason: str | None


class InvestigationRecord(NamedTuple):
    plan: ExperimentPlan
    progress: PlanProgress
    results: list[ExperimentResult]
    case: CaseSummary | None
    evidence_revision: int
    assessment: InvestigationReport | None


class PlanStore:
    """One investigation per SQLite file, with atomic reservations."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self.path = path
        self.clock = clock

    @contextmanager
    def _transaction(self, *, initialize: bool = False, readonly: bool = False):
        if not initialize and not self.path.is_file():
            raise CheckpointError("The experiment checkpoint does not exist.")
        try:
            location = self.path.resolve().as_uri() + "?mode=ro" if readonly else self.path
            with closing(sqlite3.connect(location, timeout=5, uri=readonly)) as connection, connection:
                connection.execute("PRAGMA trusted_schema = OFF")
                connection.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
                if initialize:
                    connection.execute(
                        "CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL)"
                    )
                yield connection
        except (sqlite3.Error, OSError):
            raise CheckpointError("Could not access the experiment checkpoint.") from None

    @staticmethod
    def _load(connection: sqlite3.Connection) -> _Checkpoint | None:
        row = connection.execute("SELECT payload FROM checkpoint WHERE id = 1").fetchone()
        if row is None:
            return None
        if not isinstance(row[0], str) or len(row[0]) > 2 * 1024 * 1024:
            raise CheckpointError("The experiment checkpoint exceeded its size limit.")
        try:
            return _Checkpoint.model_validate_json(row[0])
        except ValidationError:
            raise CheckpointError("The experiment checkpoint has an invalid record.") from None

    @staticmethod
    def _write(connection: sqlite3.Connection, state: _Checkpoint, *, evidence_changed: bool = True) -> None:
        if evidence_changed:
            state.evidence_revision += 1
            state.assessment = None
            state.assessment_revision = None
        payload = state.model_dump_json()
        if len(payload) > 2 * 1024 * 1024:
            raise CheckpointError("The experiment checkpoint exceeded its size limit.")
        connection.execute(
            "INSERT INTO checkpoint (id, payload) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
            (payload,),
        )

    def _required(self, connection: sqlite3.Connection) -> _Checkpoint:
        state = self._load(connection)
        if state is None:
            raise CheckpointError("The experiment checkpoint is empty.")
        return state

    def save(self, plan: ExperimentPlan, case: CaseSummary | None = None) -> PlanProgress:
        with self._transaction(initialize=True) as connection:
            state = self._load(connection)
            if state is None:
                state = _Checkpoint(plan=plan, case=case)
                self._write(connection, state)
            elif state.plan != plan:
                raise CheckpointError("This checkpoint belongs to a different experiment plan.")
            elif case is not None and state.case is None:
                state.case = case
                self._write(connection, state)
            elif case is not None and state.case != case:
                raise CheckpointError("This checkpoint belongs to a different set of original failures.")
            return self._progress(state, self.clock())

    def inspect(self) -> tuple[ExperimentPlan, PlanProgress]:
        with self._transaction() as connection:
            state = self._required(connection)
            return state.plan, self._progress(state, self.clock())

    def report(self) -> tuple[ExperimentPlan, PlanProgress, list[ExperimentResult]]:
        with self._transaction() as connection:
            state = self._required(connection)
            return state.plan, self._progress(state, self.clock()), state.results

    def investigation(self) -> InvestigationRecord:
        with self._transaction(readonly=True) as connection:
            state = self._required(connection)
            saved = state.assessment if state.assessment_revision == state.evidence_revision else None
            return InvestigationRecord(
                state.plan, self._progress(state, self.clock()), state.results, state.case, state.evidence_revision, saved,
            )

    def save_assessment(self, report: InvestigationReport, expected_revision: int) -> None:
        with self._transaction() as connection:
            state = self._required(connection)
            if state.evidence_revision != expected_revision or state.plan.id != report.investigation_id:
                raise CheckpointError("The experiment record changed while the evidence was evaluated.")
            state.assessment = report
            state.assessment_revision = expected_revision
            self._write(connection, state, evidence_changed=False)

    @staticmethod
    def _patch_cause(state: _Checkpoint, expected_revision: int, failure_id: str) -> ConfirmedCause:
        if state.evidence_revision != expected_revision or state.assessment_revision != expected_revision or not state.assessment:
            raise CheckpointError("The saved diagnosis changed. Reopen the investigation before proposing a fix.")
        decision = next((item for item in state.assessment.failures if item.failure_id == failure_id), None)
        if decision is None or decision.diagnosis != "confirmed" or decision.cause is None:
            raise CheckpointError("A confirmed source diagnosis is required for this failure.")
        return decision.cause

    def reserve_patch_request(self, expected_revision: int, failure_id: str) -> float:
        with self._transaction() as connection:
            state = self._required(connection)
            self._patch_cause(state, expected_revision, failure_id)
            budget = state.plan.budgets.patch
            now = self.clock()
            if state.patch_started_at is None:
                state.patch_started_at = now
            remaining = budget.elapsed_seconds - max(0.0, now - state.patch_started_at)
            if state.patch_requests >= 1 + budget.refinements or remaining <= 0:
                raise CheckpointError("The separate patch generation budget is exhausted.")
            state.patch_requests += 1
            self._write(connection, state, evidence_changed=False)
            return remaining

    @staticmethod
    def _has_patches(connection: sqlite3.Connection) -> bool:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'patch_candidates'"
        ).fetchone() is not None

    @staticmethod
    def _read_candidate(review: str) -> PatchCandidate:
        if not isinstance(review, str) or len(review) > 64 * 1024:
            raise CheckpointError("The saved candidate review is invalid.")
        try:
            return PatchCandidate.model_validate_json(review)
        except ValidationError:
            raise CheckpointError("The saved candidate review is invalid.") from None

    def _check_candidate(self, state: _Checkpoint, expected_revision: int, candidate: PatchCandidate) -> None:
        cause = self._patch_cause(state, expected_revision, candidate.failure_id)
        hunk = next((item for item in state.plan.hunks if item.id == cause.hunk_id), None)
        if (
            candidate.investigation_id != state.plan.id or candidate.base_revision != cause.revision
            or candidate.path != cause.path or candidate.hunk_id != cause.hunk_id
            or hunk is None or candidate.base_blob != hunk.new_blob
            or not candidate.evidence_ids or not set(candidate.evidence_ids) <= set(cause.evidence_ids)
        ):
            raise CheckpointError("The candidate is outside the saved source diagnosis.")

    def save_candidate(self, expected_revision: int, candidate: PatchCandidate, patch: bytes) -> None:
        if not patch or len(patch) > MAX_DIFF_BYTES or hashlib.sha256(patch).hexdigest() != candidate.patch_digest:
            raise CheckpointError("The candidate artifact does not match its approved digest.")
        with self._transaction() as connection:
            state = self._required(connection)
            self._check_candidate(state, expected_revision, candidate)
            connection.execute(
                "CREATE TABLE IF NOT EXISTS patch_candidates "
                "(id TEXT PRIMARY KEY, evidence_revision INTEGER NOT NULL, review TEXT NOT NULL, patch BLOB NOT NULL)"
            )
            connection.execute(
                "INSERT INTO patch_candidates (id, evidence_revision, review, patch) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(id) DO NOTHING",
                (candidate.id, expected_revision, candidate.model_dump_json(), patch),
            )

    def candidates(self, evidence_revision: int) -> list[PatchCandidate]:
        """Return review metadata for the requested evidence revision."""
        with self._transaction(readonly=True) as connection:
            if not self._has_patches(connection):
                return []
            state = self._required(connection)
            if state.evidence_revision != evidence_revision or state.assessment_revision != evidence_revision:
                return []
            rows = connection.execute(
                "SELECT review FROM patch_candidates WHERE evidence_revision = ? ORDER BY rowid", (evidence_revision,),
            )
            candidates = [self._read_candidate(review) for (review,) in rows]
            for candidate in candidates:
                self._check_candidate(state, evidence_revision, candidate)
            return candidates

    def candidate_record(self, candidate_id: str) -> tuple[PatchCandidate, int]:
        """Find review metadata even when its artifact is stale or damaged."""
        with self._transaction(readonly=True) as connection:
            row = connection.execute(
                "SELECT review, evidence_revision FROM patch_candidates WHERE id = ?", (candidate_id,),
            ).fetchone() if self._has_patches(connection) else None
            if row is None:
                raise CheckpointError("The candidate ID is unknown to this checkpoint.")
            candidate = self._read_candidate(row[0])
            if candidate.id != candidate_id or candidate.investigation_id != self._required(connection).plan.id:
                raise CheckpointError("The saved candidate identity is invalid.")
            return candidate, row[1]

    def _checked_artifact(self, connection: sqlite3.Connection, candidate_id: str) -> tuple[PatchCandidate, bytes]:
        state = self._required(connection)
        row = connection.execute(
            "SELECT review, patch FROM patch_candidates WHERE id = ? AND evidence_revision = ?",
            (candidate_id, state.evidence_revision),
        ).fetchone() if self._has_patches(connection) else None
        if row is None:
            raise CheckpointError("The candidate artifact is unavailable for the current evidence.")
        review, patch = row
        candidate = self._read_candidate(review)
        if candidate.id != candidate_id:
            raise CheckpointError("The saved candidate identity is invalid.")
        self._check_candidate(state, state.evidence_revision, candidate)
        if (
            not isinstance(patch, bytes) or not patch or len(patch) > MAX_DIFF_BYTES
            or hashlib.sha256(patch).hexdigest() != candidate.patch_digest
        ):
            raise CheckpointError("The candidate artifact does not match its approved digest.")
        return candidate, patch

    def load_candidate_patch(self, candidate_id: str) -> tuple[PatchCandidate, bytes]:
        """Return the approved artifact for validation within the workflow."""
        with self._transaction(readonly=True) as connection:
            return self._checked_artifact(connection, candidate_id)

    @staticmethod
    def _read_validation(payload: str) -> ValidationReport:
        if not isinstance(payload, str) or len(payload) > 2 * 1024 * 1024:
            raise CheckpointError("The saved validation record exceeded its size limit.")
        try:
            return ValidationReport.model_validate_json(payload)
        except ValidationError:
            raise CheckpointError("The saved validation record is invalid.") from None

    def start_validation(self, report: ValidationReport) -> None:
        with self._transaction() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS validation_runs (id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL, "
                "deadline REAL, payload TEXT NOT NULL)"
            )
            active = connection.execute(
                "SELECT id, deadline, payload FROM validation_runs WHERE candidate_id = ? AND deadline IS NOT NULL",
                (report.candidate_id,),
            ).fetchone()
            now = self.clock()
            if active is not None:
                identifier, deadline, payload = active
                if deadline > now:
                    raise CheckpointError("A validation run is already active for this candidate.")
                self._interrupt_validation(connection, identifier, payload, "The validation window expired.")
            connection.execute(
                "INSERT INTO validation_runs (id, candidate_id, deadline, payload) VALUES (?, ?, ?, ?)",
                (report.id, report.candidate_id, now + report.max_seconds + 30, report.model_dump_json()),
            )

    def _interrupt_validation(self, connection, identifier: str, payload: str, reason: str) -> None:
        abandoned = self._read_validation(payload)
        abandoned.reason = "A previous validation run ended without a final verdict."
        abandoned.stop_reason = reason
        abandoned.finished = True
        for check in abandoned.checks:
            if check.status == "running":
                check.status = "interrupted"
        connection.execute(
            "UPDATE validation_runs SET deadline = NULL, payload = ? WHERE id = ?",
            (abandoned.model_dump_json(), identifier),
        )

    def recover_validation(self, candidate_id: str) -> None:
        """Retire an interrupted validation after its exclusive worker lease was recovered."""
        with self._transaction() as connection:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'validation_runs'"
            ).fetchone()
            if table:
                row = connection.execute(
                    "SELECT id, payload FROM validation_runs WHERE candidate_id=? AND deadline IS NOT NULL", (candidate_id,),
                ).fetchone()
                if row:
                    self._interrupt_validation(connection, *row, "The previous worker was interrupted.")

    def save_validation(self, report: ValidationReport) -> None:
        with self._transaction() as connection:
            if report.finished and report.status != "unverified":
                candidate, _ = self._checked_artifact(connection, report.candidate_id)
                if candidate.patch_digest != report.patch_digest or candidate.base_revision != report.base_revision:
                    raise CheckpointError("The approved artifact changed during validation.")
            payload = report.model_dump_json()
            if len(payload) > 2 * 1024 * 1024:
                raise CheckpointError("The validation record exceeded its size limit.")
            cursor = connection.execute(
                "UPDATE validation_runs SET deadline = CASE WHEN ? THEN NULL ELSE deadline END, payload = ? "
                "WHERE id = ? AND candidate_id = ? AND deadline IS NOT NULL",
                (report.finished, payload, report.id, report.candidate_id),
            )
            if cursor.rowcount != 1:
                raise CheckpointError("The validation run is no longer active.")

    def validation_reports(self) -> list[ValidationReport]:
        """Read the latest validation run for each candidate."""
        with self._transaction(readonly=True) as connection:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'validation_runs'"
            ).fetchone()
            if table is None:
                return []
            rows = connection.execute(
                "SELECT payload FROM validation_runs WHERE rowid IN "
                "(SELECT MAX(rowid) FROM validation_runs GROUP BY candidate_id) ORDER BY rowid"
            )
            return [self._read_validation(payload) for (payload,) in rows]

    @staticmethod
    def _touch(state: _Checkpoint, now: float) -> None:
        if state.started_at is None:
            state.started_at = now
        state.last_update = max(now, state.last_update if state.last_update is not None else now)

    @staticmethod
    def _progress(state: _Checkpoint, now: float) -> PlanProgress:
        jobs = {attempt.action_id: attempt.status for attempt in state.attempts}
        completed = [action.id for action in state.plan.actions if jobs.get(action.id) == "completed"]
        interrupted = [action.id for action in state.plan.actions if jobs.get(action.id) == "interrupted"]
        running = next((action.id for action in state.plan.actions if jobs.get(action.id) == "started"), None)
        pending = [action.id for action in state.plan.actions if action.id not in jobs]
        limits = state.plan.budgets.diagnosis
        used = len(state.attempts)
        invocations = max(0, limits.invocations - used)
        measured = max(now, state.last_update if state.last_update is not None else now)
        elapsed = max(0, math.ceil(measured - state.started_at)) if state.started_at is not None else 0
        seconds = max(0, limits.elapsed_seconds - elapsed)
        refinements = max(0, limits.refinements - state.refinements)
        stop = None
        if state.plan.status == "blocked":
            stop = "The plan has no approved actions."
        elif running:
            stop = "A reserved action is still in progress. Record completion or interruption before resuming."
        elif not pending and not interrupted:
            stop = "All planned actions are complete."
        elif invocations == 0 or seconds == 0:
            stop = "The remaining diagnosis budget is exhausted."
        elif not pending:
            stop = "An interrupted action requires an explicit retry."
        return PlanProgress(
            plan_id=state.plan.id, completed=completed, interrupted=interrupted, in_progress=running,
            pending=pending, next_action=pending[0] if pending and stop is None else None, invocations_used=used,
            invocations_remaining=invocations, elapsed_seconds=elapsed, seconds_remaining=seconds,
            refinements_remaining=refinements, stop_reason=stop,
        )

    def reserve_next(self, *, retry: str | None = None, expected_action: str | None = None) -> Attempt:
        """Charge one invocation atomically before handing off an action."""
        with self._transaction() as connection:
            state = self._required(connection)
            now = self.clock()
            progress = self._progress(state, now)
            if retry is not None:
                if progress.in_progress or retry not in progress.interrupted:
                    raise CheckpointError("Only an interrupted action can be retried explicitly.")
                if progress.seconds_remaining == 0 or progress.invocations_remaining <= len(progress.pending):
                    raise CheckpointError("Reserve the remaining invocation budget for the planned controls.")
                next_id = retry
            else:
                next_id = progress.next_action
                if next_id is None:
                    raise CheckpointError(progress.stop_reason or "There is no eligible action to reserve.")
            if expected_action is not None and next_id != expected_action:
                raise CheckpointError("The next action changed while the snapshot was prepared.")
            action = next(action for action in state.plan.actions if action.id == next_id)
            attempt = Attempt(
                action_id=action.id, invocation=progress.invocations_used + 1,
                timeout_seconds=min(action.timeout_seconds, progress.seconds_remaining),
            )
            self._touch(state, now)
            state.attempts.append(attempt)
            self._write(connection, state)
            return attempt

    def finish(
        self, invocation: int, status: Literal["completed", "interrupted"], result: ExperimentResult | None = None,
    ) -> PlanProgress:
        if status not in {"completed", "interrupted"}:
            raise CheckpointError("Record completion or interruption for the reserved action.")
        with self._transaction() as connection:
            state = self._required(connection)
            attempt = next((item for item in state.attempts if item.invocation == invocation), None)
            if attempt is None or attempt.status not in {"started", status}:
                raise CheckpointError("There is no matching reservation for that outcome.")
            if result is not None:
                action = next(item for item in state.plan.actions if item.id == attempt.action_id)
                if (
                    result.invocation != invocation or result.action_id != action.id or result.revision != action.revision
                    or result.profile_id != action.profile_id or result.hunk_id != action.hunk_id or result.role != action.role
                    or (status == "interrupted") != (result.status in {"interrupted", "timed_out"})
                ):
                    raise CheckpointError("The result does not match the reservation.")
                existing = next((item for item in state.results if item.invocation == invocation), None)
                if attempt.status != "started" and existing != result:
                    raise CheckpointError("The reservation already has a different outcome.")
                if existing is None:
                    state.results.append(result)
            now = self.clock()
            if attempt.status == "started":
                attempt.status = status
                self._touch(state, now)
                self._write(connection, state)
            return self._progress(state, now)

    def reserve_refinement(self) -> PlanProgress:
        with self._transaction() as connection:
            state = self._required(connection)
            now = self.clock()
            progress = self._progress(state, now)
            if state.plan.status == "blocked" or not progress.seconds_remaining or not progress.refinements_remaining:
                raise CheckpointError("The diagnosis refinement budget is unavailable.")
            state.refinements += 1
            self._touch(state, now)
            self._write(connection, state)
            return self._progress(state, now)
