import hashlib
import json
import os
import sqlite3
from contextlib import closing

import pytest

from ci_agent.investigation.capture import capture_case
from ci_agent.investigation.plan_state import PlanStore
from ci_agent.investigation.planner import stable_id
from test_cli import run_cli
from test_docker_runner import shipping_plan
from test_repository import git, shipping


def test_real_validation_distinguishes_threshold_recovery_from_regression(shipping, tmp_path):
    image = os.environ.get("CI_AGENT_TEST_VALIDATION_IMAGE")
    if not image:
        pytest.skip("Set CI_AGENT_TEST_VALIDATION_IMAGE to the locally built validation image ID.")
    repo = shipping[0]
    analysis, plan = shipping_plan(shipping)
    state = tmp_path / "validation.sqlite"
    store = PlanStore(state)
    store.save(plan, capture_case(analysis, plan))
    source = repo / "src" / "shipping.py"
    source.write_text("local edits stay here\n", encoding="utf-8")
    before = git(repo, "status", "--porcelain")
    head = git(repo, "rev-parse", "HEAD")
    branch = git(repo, "symbolic-ref", "HEAD")

    def invoke(command, *options):
        response = run_cli(command, "--state", state, "--repo", repo, *options, "--format", "json")
        assert response.returncode in {0, 1}, response.stdout + response.stderr
        return response.returncode, json.loads(response.stdout)

    code, diagnosis = invoke("investigate", "--image", image)
    assert code == 0, diagnosis
    code, proposal = invoke("propose-patch")
    assert code == 0, proposal
    review, exact = store.load_candidate_patch(proposal["candidate"]["id"])
    observation_before = store.investigation()

    def validate(identifier, *extra):
        return invoke("validate", "--image", image, "--candidate", identifier, *extra)

    code, limited = validate(review.id, "--runs", "8")
    assert code == 1 and limited["status"] == "unverified"
    assert {item["status"] for item in limited["checks"]} == {"never_started"}

    code, verified = validate(review.id)
    assert code == 0 and verified["status"] == "verified", verified
    assert verified["target_recovered"] and verified["baseline_reproduced"]
    assert verified["patch_digest"] == hashlib.sha256(exact).hexdigest()
    assert len(verified["checks"]) == 10
    patched_suite = next(check for check in verified["checks"] if check["side"] == "candidate" and check["kind"] == "suite")
    assert sorted(node.rsplit("::", 1)[1] for node in patched_suite["observation"]["started"]) == [
        "test_above_threshold", "test_below_threshold", "test_exact_threshold",
    ]

    alternative = exact.replace(b"+    return cents >= 5000", b"+    return True")
    digest = hashlib.sha256(alternative).hexdigest()
    alternative_id = stable_id("candidate", {"digest": digest, "investigation": plan.id})
    other = review.model_copy(update={"id": alternative_id, "patch_digest": digest, "display_diff": alternative.decode()})
    store.save_candidate(observation_before.evidence_revision, other, alternative)
    code, failed = validate(alternative_id)
    assert code == 1 and failed["status"] == "failed", failed
    assert failed["target_recovered"] and failed["baseline_reproduced"]
    assert failed["regressions"][0]["subject"].endswith("::test_below_threshold")
    assert failed["regressions"][0]["check"] == "related"

    saved = run_cli("report", "--state", state, "--format", "json")
    assert saved.returncode == 0, saved.stdout + saved.stderr
    report = json.loads(saved.stdout)
    assert {entry["candidate_id"]: entry for entry in report["validations"]} == {review.id: verified, alternative_id: failed}
    assert report["failures"][0]["diagnosis"] == "confirmed"
    assert report["failures"][0]["fix_status"] == "failed"
    assert store.investigation().results == observation_before.results
    assert store.investigation().evidence_revision == observation_before.evidence_revision
    assert git(repo, "status", "--porcelain") == before
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "symbolic-ref", "HEAD") == branch
    assert source.read_text(encoding="utf-8") == "local edits stay here\n"

    with closing(sqlite3.connect(state)) as connection, connection:
        connection.execute("UPDATE patch_candidates SET patch = ? WHERE id = ?", (b"changed bytes", review.id))
    code, changed = validate(review.id)
    assert code == 1 and changed["status"] == "unverified" and "digest" in changed["reason"]
    assert {item["status"] for item in changed["checks"]} == {"never_started"}

    store.reserve_refinement()
    code, stale = validate(alternative_id)
    assert code == 1 and stale["status"] == "unverified" and "current evidence" in stale["reason"]
