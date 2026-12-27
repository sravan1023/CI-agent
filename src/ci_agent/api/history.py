"""Read-only projections of job investigations and their saved evidence."""

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from ci_agent.integrations.github.store import GitHubStore
from ci_agent.investigation.plan_state import CheckpointError, PlanStore
from ci_agent.redaction import clean


def _text(value, limit=512):
    if not isinstance(value, str):
        return None
    safe = clean(value)
    return safe if len(safe) <= limit else safe[:limit] + "\n… [excerpt shortened]"


def _pick(data, *names):
    return {name: _text(data.get(name)) for name in names}


def _evidence(item):
    return {**_pick(item, "source", "location"), "excerpt": _text(item.get("excerpt"), 3000)}


def _check(item):
    observation = item.get("observation") or {}
    return {
        **_pick(item, "side", "kind", "status", "reason"),
        "seconds": observation.get("duration_seconds"),
        "collected": len(observation.get("collected", [])) if observation else None,
        "started": len(observation.get("started", [])) if observation else None,
        "failures": [_text(match.get("node_id")) for match in observation.get("failure_matches", [])[:20]],
        "skips": [_text(event.get("node_id")) for event in observation.get("observations", []) if event.get("outcome") == "skipped"][:20],
        "log": _text(observation.get("log_excerpt"), 6000),
    }


def _validation(item):
    return {
        **_pick(item, "id", "candidate_id", "patch_digest", "status", "reason", "stop_reason"),
        "recovered": item.get("target_recovered"),
        "reproduced": item.get("baseline_reproduced"),
        "checks": [_check(check) for check in item.get("checks", [])[:10]],
    }


def _candidate(item):
    return {
        **_pick(item, "id", "path", "patch_digest", "rationale", "expected_behavior"),
        "diff": _text(item.get("display_diff"), 16000),
    }


def _checkpoint(path: Path, report: dict, investigation: dict):
    if not path.is_file():
        return [], [], {}
    try:
        store = PlanStore(path)
        saved = store.investigation()
        if saved.plan.id != investigation.get("investigation_id") or saved.plan.investigated_revision != report.get("tested_sha"):
            return [], [], {}
        candidates = [item.model_dump() for item in store.candidates(saved.evidence_revision)]
        comparisons = [item.model_dump() for item in saved.plan.comparisons]
        logs = {item.invocation: _text(item.log_excerpt, 4000) for item in saved.results}
        return candidates, comparisons, logs
    except (CheckpointError, OSError):
        return [], [], {}


def _failure(failure, decision, ranking, investigation, checkpoint):
    identifier = failure["id"]
    candidates, comparisons, logs = checkpoint
    observations = failure.get("observations", [])
    evidence = [_evidence(item) for observation in observations[:10] for item in observation.get("evidence", [])[:5]]
    if failure.get("assertion"):
        assertion = _evidence(failure["assertion"])
        evidence = [assertion, *(item for item in evidence if item != assertion)]
    cause = decision.get("cause") or {}
    history = {item["id"]: _candidate(item) for item in candidates if item.get("failure_id") == identifier}
    current = decision.get("candidate")
    if current:
        history[current["id"]] = _candidate(current)
    validations = [_validation(item) for item in investigation.get("validations", []) if item.get("failure_id") == identifier]
    refs = {item["evidence_id"]: _text(item.get("text"), 2000) for item in ranking.get("context", {}).get("items", [])}
    runs = [{
        **_pick(item, "id", "action_id", "role", "outcome", "detail", "revision"),
        "log": logs.get(item.get("invocation")),
    } for item in decision.get("evidence", [])]
    actions = {item["action_id"]: item["id"] for item in runs}
    return {
        **_pick(failure, "id", "test_id", "case_name", "category", "exception", "message"),
        **_pick(decision, "diagnosis", "fix_status", "reason", "next_experiment"),
        "step": next((_text(obs["step"]) for obs in observations if obs.get("step")), None),
        "evidence": evidence,
        "sources": [{**_pick(item, "id", "location", "source"), "excerpt": refs.get(item["id"])}
                    for item in ranking.get("evidence", decision.get("source_evidence", []))[:60]],
        "suspects": [{
            "path": _text(item["path"]), "score": item.get("score"),
            "reasons": [_text(entry.get("reason")) for entry in item.get("contributions", [])],
        } for item in ranking.get("suspects", [])] or [
            {"path": _text(path), "score": None, "reasons": []} for path in decision.get("suspects", [])
        ],
        "hypotheses": [{
            **_pick(item, "hypothesis_id", "mechanism", "state", "reason"),
            "references": [_text(ref) for ref in item.get("evidence_ids", []) + item.get("supporting_evidence_ids", [])],
            "conflicts": [_text(ref) for ref in item.get("conflicting_evidence_ids", [])],
        } for item in decision.get("hypothesis_assessments", [])],
        "cause": {
            **_pick(cause, "path", "statement"), "start": cause.get("start_line"), "end": cause.get("end_line"),
            "controls": [_text(ref) for ref in cause.get("evidence_ids", [])],
        } if cause else None,
        "runs": runs,
        "comparisons": [{
            "factor": _text(item["factor"]), "falsifier": _text(item["falsifier"]),
            "runs": [actions.get(item[key]) for key in ("control_id", "trial_id", "restored_control_id") if item.get(key)],
        } for item in comparisons if item["failure_id"] == identifier],
        "candidates": list(history.values()), "validations": validations,
    }


# Read only display metadata for the list. Discovery rows have job_id zero.
_METADATA = """
SELECT id, repository_id, run_id, attempt, job_id, updated_at, publication,
       CASE WHEN stage='publish' THEN 'done' ELSE status END AS state,
       COALESCE(json_extract(report,'$.repository'), CAST(repository_id AS TEXT)) AS repository,
       COALESCE(json_extract(report,'$.branch'),json_extract(job_input,'$.run.head_branch')) AS branch,
       COALESCE(json_extract(report,'$.job_name'),json_extract(job_input,'$.job.name')) AS job,
       json_extract(report,'$.tested_sha') AS sha, json_extract(report,'$.completeness') AS completeness,
       (SELECT json_group_array(json_object('diagnosis',json_extract(f.value,'$.diagnosis'),
                 'fix',json_extract(f.value,'$.fix_status')))
        FROM json_each(report,'$.investigation.failures') f) AS outcomes
FROM github_work WHERE job_id>0 AND repository_id IN ({scope})
"""


def _summary(row):
    return {
        "id": "-".join(str(row[key]) for key in ("repository_id", "run_id", "attempt", "job_id")),
        "repository_id": str(row["repository_id"]), "run": str(row["run_id"]), "attempt": row["attempt"],
        "job_id": str(row["job_id"]), "updated": row["updated_at"],
        **{key: _text(row[key]) for key in ("job", "branch", "repository", "state", "sha", "publication", "completeness")},
        "outcomes": [{key: _text(value, 30) for key, value in item.items()} for item in json.loads(row["outcomes"])],
    }


class History:
    def __init__(self, path: Path):
        self.store = GitHubStore(path, initialize=False)

    @staticmethod
    def _query(scope):
        return _METADATA.format(scope=", ".join("?" for _ in scope))

    def page(self, scope, repository, branch, status, search, page, size, *, day: date | None = None):
        query = self._query(scope)
        parameters = list(scope)
        filters = []
        if repository:
            filters.append("repository_id=?")
            parameters.append(repository)
        if branch:
            filters.append("branch=?")
            parameters.append(branch)
        search = search.strip()
        if search:
            filters.append("""
                instr(lower(coalesce(job,'') || ' ' || repository || ' ' || coalesce(branch,'')
                            || ' ' || coalesce(sha,'') || ' ' || run_id), lower(?))>0
            """)
            parameters.append(search)
        if status:
            filters.append("""(state=? OR completeness=? OR EXISTS (
                SELECT 1 FROM json_each(outcomes) o WHERE json_extract(o.value,'$.diagnosis')=?
                OR json_extract(o.value,'$.fix')=?))""")
            parameters.extend([status] * 4)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        source = f"WITH jobs AS ({query}) "
        today = datetime.now(UTC).date()
        days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
        week_start = datetime.combine(days[0], time.min, UTC).timestamp()
        week_end = week_start + 7 * 86400
        with self.store._db() as db:
            options = db.execute(source + "SELECT DISTINCT repository_id, repository, branch FROM jobs ORDER BY repository, branch", scope)
            repositories, branches = {}, set()
            for row in options:
                key = str(row["repository_id"])
                if row["repository"] != key or key not in repositories:
                    repositories[key] = _text(row["repository"])
                if row["branch"] and (not repository or key == repository):
                    branches.add(_text(row["branch"]))
            activity_where = (" AND " if where else " WHERE ") + "updated_at>=? AND updated_at<?"
            activity = dict(db.execute(
                source + "SELECT date(updated_at,'unixepoch'), count(*) FROM jobs"
                + where + activity_where + " GROUP BY 1",
                [*parameters, week_start, week_end],
            ))
            if day is not None:
                start = datetime.combine(day, time.min, UTC).timestamp()
                where += (" AND " if where else " WHERE ") + "updated_at>=? AND updated_at<?"
                parameters.extend([start, start + 86400])
            counts = db.execute(source + """
                SELECT count(*) AS total,
                  count(*) FILTER (WHERE EXISTS (SELECT 1 FROM json_each(outcomes) WHERE json_extract(value,'$.diagnosis')='confirmed')) AS confirmed,
                  count(*) FILTER (WHERE EXISTS (SELECT 1 FROM json_each(outcomes) WHERE json_extract(value,'$.fix')='verified')) AS verified,
                  count(*) FILTER (WHERE EXISTS (SELECT 1 FROM json_each(outcomes) WHERE json_extract(value,'$.fix')='failed')) AS failed
                FROM jobs""" + where, parameters).fetchone()
            rows = db.execute(source + "SELECT * FROM jobs" + where + " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                              [*parameters, size, (page - 1) * size])
            items = [_summary(row) for row in rows]
        return {
            "items": items, "counts": dict(counts), "repositories": repositories, "branches": sorted(branches),
            "activity": [{"day": key, "jobs": activity.get(key, 0)} for key in (day.isoformat() for day in days)],
        }

    def detail(self, scope, identity):
        names = ("repository_id", "run_id", "attempt", "job_id")
        values = [int(part) for part in identity.split("-")]
        if any(value >= 2**63 for value in values):
            return None
        query = self._query(scope) + " AND " + " AND ".join(f"{name}=?" for name in names)
        with self.store._db() as db:
            row = db.execute(query, [*scope, *values]).fetchone()
            if not row:
                return None
            raw = db.execute("SELECT report, error FROM github_work WHERE id=?", (row["id"],)).fetchone()
        report = json.loads(raw["report"] or "{}")
        if report and any(report.get(key) != value for key, value in zip(names, values)):
            return None
        investigation = report.get("investigation") or {}
        analysis = report.get("analysis") or {}
        decisions = {item["failure_id"]: item for item in investigation.get("failures", [])}
        rankings = {item["failure_id"]: item for item in (analysis.get("localization") or {}).get("failures", [])}
        path = self.store.path.parent / (self.store.path.name + ".checkpoints") / f"job-{row['id']}.sqlite"
        checkpoint = _checkpoint(path, report, investigation)
        failures = {item["id"]: item for item in analysis.get("failures", [])}
        for key, item in decisions.items():
            failures.setdefault(key, {"id": key, "test_id": item.get("test_id")})
        return {
            **_summary(row), "head_sha": _text(report.get("head_sha")), "error": _text(raw["error"]),
            "steps": [_text(step.get("name")) for step in report.get("steps", []) if step.get("conclusion") == "failure"],
            "diagnostics": [_text(note) for note in report.get("diagnostics", [])[:20]],
            "failures": [_failure(item, decisions.get(key, {}), rankings.get(key, {}), investigation, checkpoint)
                         for key, item in failures.items()],
        }
