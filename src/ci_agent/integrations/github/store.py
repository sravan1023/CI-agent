"""Durable installation-scoped work, leases, and publication state."""

import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ci_agent.integrations.github.models import JobInput, JobReport, RunKey

LEASE_SECONDS = 60
ATTEMPTS = 3


@dataclass(frozen=True)
class Work:
    id: int
    lease: str
    repo: RunKey
    stage: str
    attempts: int
    job: JobInput | None
    report: JobReport | None
    create_started: bool


class GitHubStore:
    def __init__(self, path: Path, clock=time.time, *, initialize: bool = True):
        self.path = path
        self.clock = clock
        if not initialize:
            return
        with self._db(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS deliveries (id TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS github_work (
                id INTEGER PRIMARY KEY, repository_id INTEGER NOT NULL, run_id INTEGER NOT NULL,
                attempt INTEGER NOT NULL, job_id INTEGER NOT NULL, run_key TEXT NOT NULL, job_input TEXT,
                stage TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
                next_at REAL NOT NULL DEFAULT 0, lease TEXT, lease_until REAL, updated_at REAL NOT NULL,
                report TEXT, error TEXT, publication TEXT NOT NULL DEFAULT 'preview',
                create_started INTEGER NOT NULL DEFAULT 0, comment_id INTEGER,
                UNIQUE (repository_id, run_id, attempt, job_id)
            )""")

    @contextmanager
    def _db(self, *, write=False):
        location = self.path if write else self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(location, timeout=3.0, uri=not write)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    def _insert(self, db, run: RunKey, job: JobInput | None = None) -> bool:
        cursor = db.execute(
            "INSERT OR IGNORE INTO github_work (repository_id, run_id, attempt, job_id, run_key, job_input, stage, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
                run.repository_id, run.run_id, run.attempt, job.job.id if job else 0, run.model_dump_json(),
                job.model_dump_json() if job else None, "investigate" if job else "discover", self.clock(),
            ),
        )
        return cursor.rowcount == 1

    def accept(self, delivery_id: str, run: RunKey) -> bool:
        with self._db(write=True) as db:
            delivery = db.execute("INSERT OR IGNORE INTO deliveries VALUES (?)", (delivery_id,))
            return delivery.rowcount == 1 and self._insert(db, run)

    def claim(self) -> Work | None:
        now = self.clock()
        with self._db(write=True) as db:
            db.execute(
                "UPDATE github_work SET status='failed', lease=NULL, lease_until=NULL, updated_at=?, "
                "publication=CASE WHEN stage='publish' THEN 'failed' ELSE publication END, error=? "
                "WHERE status='running' AND lease_until<=? AND attempts>=?",
                (now, "The worker lease expired and the retry budget was exhausted.", now, ATTEMPTS),
            )
            row = db.execute(
                "SELECT * FROM github_work WHERE (status='queued' AND next_at<=?) "
                "OR (status='running' AND lease_until<=?) ORDER BY next_at, id LIMIT 1", (now, now),
            ).fetchone()
            if row is None:
                return None
            lease = uuid4().hex
            db.execute(
                "UPDATE github_work SET status='running', attempts=attempts+1, lease=?, lease_until=?, updated_at=? WHERE id=?",
                (lease, now + LEASE_SECONDS, now, row["id"]),
            )
            return Work(
                row["id"], lease, RunKey.model_validate_json(row["run_key"]), row["stage"], row["attempts"] + 1,
                JobInput.model_validate_json(row["job_input"]) if row["job_input"] else None,
                JobReport.model_validate_json(row["report"]) if row["report"] else None, bool(row["create_started"]),
            )

    def renew(self, work: Work) -> bool:
        now = self.clock()
        with self._db(write=True) as db:
            return db.execute(
                "UPDATE github_work SET lease_until=?, updated_at=? WHERE id=? AND lease=? AND lease_until>?",
                (now + LEASE_SECONDS, now, work.id, work.lease, now),
            ).rowcount == 1

    def discover(self, work: Work, jobs: list[JobInput]) -> None:
        with self._db(write=True) as db:
            if self._transition(db, work, status="done"):
                for job in jobs:
                    self._insert(db, work.repo, job)

    def _transition(self, db, work: Work, **values) -> bool:
        now = self.clock()
        fields = dict(values, updated_at=now, lease=None, lease_until=None)
        assignments = ", ".join(f"{field}=?" for field in fields)
        return db.execute(
            f"UPDATE github_work SET {assignments} WHERE id=? AND lease=? AND lease_until>?",
            (*fields.values(), work.id, work.lease, now),
        ).rowcount == 1

    def complete(self, work: Work, report: JobReport, publish: bool) -> None:
        with self._db(write=True) as db:
            self._transition(
                db, work, status="queued" if publish else "done", stage="publish" if publish else "investigate",
                publication="pending" if publish else "preview", attempts=0, error=None, report=report.model_dump_json(),
            )

    def begin_comment(self, work: Work) -> bool:
        with self._db(write=True) as db:
            return db.execute(
                "UPDATE github_work SET create_started=1 WHERE id=? AND lease=? AND lease_until>? AND create_started=0",
                (work.id, work.lease, self.clock()),
            ).rowcount == 1

    def finish_publication(self, work: Work, status: str, *, comment_id: int | None = None, error: str | None = None) -> None:
        with self._db(write=True) as db:
            self._transition(db, work, status="done", publication=status, comment_id=comment_id, error=error)

    def fail(self, work: Work, reason: str, *, retry: bool, delay: float = 0) -> None:
        with self._db(write=True) as db:
            retry = retry and work.attempts < ATTEMPTS
            fields = dict(status="queued" if retry else "failed", error=reason, next_at=self.clock() + max(delay, 2 ** work.attempts))
            if work.stage == "publish" and not retry:
                fields["publication"] = "failed"
            self._transition(db, work, **fields)

    def records(self, *, limit: int = 50, before: int = 2**63 - 1) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT id, repository_id, run_id, attempt, job_id, stage, status, updated_at, error, publication, "
                "comment_id, report FROM github_work WHERE id<? ORDER BY id DESC LIMIT ?", (before, limit),
            )
            records = [dict(row) for row in rows]
        for record in records:
            if record["report"] is not None:
                record["report"] = JobReport.model_validate_json(record["report"]).model_dump(mode="json")
        return records
