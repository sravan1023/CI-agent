"""Serve disposable, synthetic investigation history for the dashboard walkthrough."""

import argparse
import hashlib
import tempfile
import time
from pathlib import Path

import uvicorn

from ci_agent.api.dashboard import history_app
from ci_agent.api.history import History
from ci_agent.integrations.github.models import Job, JobInput, JobReport, RunKey, WorkflowRun
from ci_agent.integrations.github.store import GitHubStore

HERE = Path(__file__).resolve().parent
REPOSITORIES = {1: "acme/checkout", 2: "acme/api", 3: "acme/web", 4: "acme/infra"}
JOBS = [
    ("Shipping rules", 1, "fix/shipping-cutoff", "confirmed", "failed", 3),
    ("API integration", 2, "main", "confirmed", "verified", 12),
    ("Browser tests", 3, "feat/cart", "inconclusive", "none", 28),
    ("Deploy staging", 4, "main", "blocked", "none", 2 * 1440 + 48),
    ("Shipping rules", 1, "fix/free-shipping", "confirmed", "verified", 2 * 1440 + 70),
    ("Python tests", 2, "fix/session-ttl", "confirmed", "candidate", 3 * 1440 + 134),
    ("Checkout tests", 1, "main", "confirmed", "none", 4 * 1440 + 173),
    ("Build frontend", 3, "feat/nav", "inconclusive", "none", 4 * 1440 + 301),
    ("Smoke tests", 4, "release/2.6", "blocked", "none", 4 * 1440 + 390),
    ("API integration", 2, "main", "confirmed", "unverified", 5 * 1440 + 420),
    ("Browser tests", 3, "main", "inconclusive", "none", 6 * 1440 + 501),
    ("Shipping rules", 1, "release/2.5", "confirmed", "verified", 6 * 1440 + 520),
]


def shipping(fix, revision):
    failed = fix == "failed"
    change = "True" if failed else "cents >= 5000"
    diff = f"--- a/src/shipping.py\n+++ b/src/shipping.py\n@@ -2 +2 @@\n-    return cents > 5000\n+    return {change}\n"
    digest = hashlib.sha256(diff.encode()).hexdigest()
    target = "tests/test_shipping.py::test_exact_threshold"
    neighbor = "tests/test_shipping.py::test_below_threshold"
    controls = ["run-1", "run-3", "run-4"]
    checks = []
    for side in ("baseline", "candidate"):
        for kind in ("target", "related", "suite", "lint", "typecheck"):
            nodes = [target] if kind == "target" else [target, neighbor, "tests/test_shipping.py::test_above_threshold"] if kind in ("suite", "related") else []
            issue = target if side == "baseline" and nodes else neighbor if side == "candidate" and failed and neighbor in nodes else None
            checks.append({"kind": kind, "side": side, "status": "failed" if issue else "passed", "observation": {
                "duration_seconds": 1.23, "collected": nodes, "started": nodes,
                "failure_matches": [{"node_id": issue}] if issue else [],
                "log_excerpt": "FAILED " + issue + ("\nassert not qualifies_for_free_shipping(4999)" if issue == neighbor else "\nassert qualifies_for_free_shipping(5000)") if issue else "Check passed.",
            }})
    failure = {"id": "failure-1", "category": "test", "test_id": target, "exception": "AssertionError",
               "message": "Expected free shipping at 5,000 cents.", "observations": [{"step": "Run pytest"}],
               "assertion": {"source": "log", "location": "line 11", "excerpt": "assert qualifies_for_free_shipping(5000)\nE    assert False"}}
    decision = {
        "failure_id": "failure-1", "diagnosis": "confirmed", "fix_status": fix,
        "reason": "The strict comparison excludes orders at exactly $50. Reversing the change restored the expected behavior.",
        "cause": {"path": "src/shipping.py", "start_line": 2, "end_line": 2, "evidence_ids": controls},
        "suspects": ["src/shipping.py", "tests/test_shipping.py"],
        "hypothesis_assessments": [{"hypothesis_id": "h1", "mechanism": "The cutoff excludes the boundary.",
                                    "state": "supported", "reason": "The reversal passed the same test.", "evidence_ids": controls}],
        "evidence": [{"id": f"run-{index}", "role": role, "outcome": outcome,
                      "revision": "d7cbcb8e31d97244c2ac7960e0069c60726e5e42" if role == "revision_control" else revision}
                     for index, (role, outcome) in enumerate([
            ("baseline", "original_failure"), ("revision_control", "passed"), ("hunk_reversal", "passed"),
            ("restored_baseline", "original_failure")], 1)],
        "candidate": {"id": "candidate-1", "patch_digest": digest, "display_diff": diff, "path": "src/shipping.py",
                      "rationale": "Make the threshold order eligible for free shipping."},
    }
    validation = {"failure_id": "failure-1", "id": "validation-1", "status": fix, "target_recovered": True,
                  "candidate_id": "candidate-1", "patch_digest": digest, "checks": checks,
                  "reason": "The $49.99 order incorrectly qualified for free shipping." if failed else "All five paired checks passed."}
    return {"failures": [failure]}, {"failures": [decision], "validations": [validation]}


def seed(path):
    store = GitHubStore(path)
    now = time.time()
    midnight = now // 86400 * 86400
    for index, (name, repo, branch, diagnosis, fix, minutes) in reversed(list(enumerate(JOBS))):
        key = RunKey(repository_id=repo, installation_id=1, workflow_id=1, run_id=2841-index, attempt=1)
        run = WorkflowRun(id=key.run_id, workflow_id=1, run_attempt=1, status="completed", conclusion="failure")
        job = Job(id=72-index, run_id=run.id, name=name, status="completed", conclusion="failure")
        updated = max(now - minutes * 60, midnight - (minutes // 1440) * 86400)
        store.clock = lambda: updated
        store.accept(str(index), key)
        store.discover(store.claim(), [JobInput(run=run, job=job)])
        revision = hashlib.sha256(str(index).encode()).hexdigest()[:40]
        if name == "Shipping rules":
            analysis, investigation = shipping(fix, revision)
        else:
            analysis = {"failures": [{"id": "failure-1", "test_id": name, "category": "test"}]}
            investigation = {"failures": [{"failure_id": "failure-1", "diagnosis": diagnosis, "fix_status": fix}]}
        if index == 2:
            analysis["failures"].append({"id": "failure-2", "test_id": "tests/" + "checkout/" * 16 + "test_cart.py::test_load",
                                         "assertion": {"source": "log", "location": "line 21", "excerpt": "<script>alert(1)</script>"}})
            investigation["failures"].append({"failure_id": "failure-2", "diagnosis": "confirmed", "fix_status": "candidate",
                                             "candidate": {"id": "candidate-2", "display_diff": "+ line of code\n" * 1800}})
        store.complete(store.claim(), JobReport(
            repository_id=repo, repository=REPOSITORIES[repo], run_id=run.id, attempt=1, job_id=job.id, job_name=name,
            branch=branch, tested_sha=revision, analysis=analysis,
            investigation=investigation, completeness="complete",
        ), False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8012)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="ci-agent-dashboard-") as folder:
        database = Path(folder) / "demo.sqlite"
        seed(database)
        app = history_app(History(database), HERE / "dist", lambda: ("Demo", list(REPOSITORIES)), demo=True)
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False)
