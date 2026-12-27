import hashlib
import io
import json
import os
import sqlite3
import tarfile
import threading
import time
from pathlib import Path

import pytest

from ci_agent.analysis import analyze
from ci_agent.investigation.capture import capture_case
from ci_agent.investigation.evaluate import evaluate
from ci_agent.investigation.hypotheses import run_hypotheses
from ci_agent.investigation.plan_state import CheckpointError, PlanStore
from ci_agent.investigation.planner import build_plan
from ci_agent.patches.generate import propose_patch
from ci_agent.sandbox.actions import (
    DEFAULT_PROFILE, OrderedSelection, RunnerProfile, TestInvocation as Invocation, TestSelection as Selection,
)
from ci_agent.sandbox.docker_backend import DockerBackend, DockerError
from ci_agent.sandbox.runner import ImageBinding, _execute, run_checkpoint
from ci_agent.sandbox.snapshot import seed_archive
from test_cli import run_cli
from test_repository import SHIPPING, git, shipping


def shipping_plan(fixture):
    repo, parent, failing = fixture
    analysis = analyze(SHIPPING / "actions.log", repo=repo, revision=failing, base=parent)
    analysis.hypotheses = run_hypotheses(analysis, "scripted")
    return analysis, build_plan(analysis)


def test_snapshot_reads_committed_bytes_and_reverses_only_the_hunk(shipping):
    repo, _, _ = shipping
    _, plan = shipping_plan(shipping)
    source = repo / "src" / "shipping.py"
    source.write_text("dirty working tree\n", encoding="utf-8")
    seed, _ = seed_archive(repo, plan.actions[2], plan.hunks[0])
    with tarfile.open(fileobj=io.BytesIO(seed)) as archive:
        assert archive.extractfile("src/shipping.py").read().endswith(b"return cents >= 5000\n")
        assert archive.extractfile("status.txt").read() == b"Shipping service online\n"
        assert ".git/config" not in archive.getnames()
    assert source.read_text(encoding="utf-8") == "dirty working tree\n"


def test_unavailable_docker_leaves_all_actions_unreserved(shipping, tmp_path):
    class Offline:
        def check_image(self, _image):
            raise DockerError("The local Linux Docker engine is unavailable.")

    _, plan = shipping_plan(shipping)
    store = PlanStore(tmp_path / "offline.sqlite")
    store.save(plan)
    result = run_checkpoint(store, shipping[0], Offline(), [
        ImageBinding(runtime="python", dependencies="project-dependencies", image_id="sha256:" + "a" * 64),
    ])
    assert result.blocked_reason == "The local Linux Docker engine is unavailable."
    assert result.progress.invocations_used == 0 and result.results == []


@pytest.fixture
def docker_runner(tmp_path):
    image = os.environ.get("CI_AGENT_TEST_IMAGE")
    if not image:
        pytest.skip("Set CI_AGENT_TEST_IMAGE to the locally built runner image ID.")
    config = tmp_path / "docker-config"
    config.mkdir()
    backend = DockerBackend(config)
    backend.check_image(image)
    return backend, image


def test_real_shipping_reversal_and_restored_baseline(docker_runner, shipping, tmp_path):
    _, image = docker_runner
    analysis, plan = shipping_plan(shipping)
    state = tmp_path / "shipping.sqlite"
    PlanStore(state).save(plan, capture_case(analysis, plan))
    repo, _, _ = shipping
    dirty = repo / "src/shipping.py"
    dirty.write_text("unchanged by Docker\n", encoding="utf-8")
    status_before = git(repo, "status", "--porcelain")
    process = run_cli("investigate", "--state", state, "--repo", repo, "--image", image, "--format", "json")
    assert process.returncode == 0, process.stdout + process.stderr
    report = json.loads(process.stdout)
    decision, = report["failures"]
    assert decision["diagnosis"] == "confirmed" and decision["fix_status"] == "none", report
    assert decision["cause"]["path"] == "src/shipping.py"
    assert {item["state"] for item in decision["hypothesis_assessments"]} == {"supported", "contradicted"}
    results = [item.model_dump(mode="json") for item in PlanStore(state).report()[2]]
    original = analysis.failures[0].signature
    assert [item["status"] for item in results] == ["failed", "passed", "passed", "failed"]
    assert results[0]["failure_signatures"] == results[3]["failure_signatures"] == [original]
    assert all(item["image_id"] == image and item["cleanup_complete"] for item in results)
    assert len({tuple(item["started"]) for item in results}) == 1
    assert dirty.read_text(encoding="utf-8") == "unchanged by Docker\n"
    assert git(repo, "status", "--porcelain") == status_before
    again = run_cli("run-plan", "--state", state, "--repo", repo, "--image", image, "--format", "json")
    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout)["results"] == results
    before = state.read_bytes()
    replay = run_cli("report", plan.id, "--state", state, "--format", "json")
    assert replay.returncode == 0 and json.loads(replay.stdout) == report
    assert state.read_bytes() == before

    incomplete = tmp_path / "missing-restored.sqlite"
    replay_store = PlanStore(incomplete)
    replay_store.save(plan, capture_case(analysis, plan))
    for observation in PlanStore(state).report()[2][:-1]:
        attempt = replay_store.reserve_next(expected_action=observation.action_id)
        replay_store.finish(attempt.invocation, "completed", observation)
    comparison = run_cli("report", "--state", incomplete, "--format", "json")
    assert comparison.returncode == 1
    weaker, = json.loads(comparison.stdout)["failures"]
    assert weaker["diagnosis"] == "inconclusive"
    assert "restored baseline" in weaker["reason"]
    record = replay_store.investigation()
    replay_store.save_assessment(evaluate(record), record.evidence_revision)
    before = incomplete.read_bytes()
    declined = run_cli("propose-patch", "--state", incomplete, "--repo", repo, "--format", "json")
    assert declined.returncode == 1 and json.loads(declined.stdout)["status"] == "ineligible"
    assert incomplete.read_bytes() == before

    store = PlanStore(state)
    revision = store.investigation().evidence_revision
    before = state.read_bytes()
    blocked = propose_patch(store, repo, provider_name="openai", model="test-model", settings={})
    assert blocked.status == "blocked" and "local policy" in blocked.reason
    assert state.read_bytes() == before
    proposal = run_cli("propose-patch", "--state", state, "--repo", repo, "--format", "json")
    assert proposal.returncode == 0, proposal.stdout + proposal.stderr
    proposed = json.loads(proposal.stdout)
    assert proposed["status"] == "candidate"
    review = proposed["candidate"]
    candidate, patch = store.load_candidate_patch(review["id"])
    assert candidate.model_dump(mode="json") == review
    assert patch == (
        b"--- a/src/shipping.py\n+++ b/src/shipping.py\n@@ -2 +2 @@\n"
        b"-    return cents > 5000\n+    return cents >= 5000\n"
    )
    assert review["patch_digest"] == hashlib.sha256(patch).hexdigest()
    assert review["evidence_ids"] == decision["cause"]["evidence_ids"]
    assert review["added_lines"] == review["removed_lines"] == 1
    assert [item.model_dump(mode="json") for item in store.report()[2]] == results
    assert store.investigation().evidence_revision == revision
    assert git(repo, "status", "--porcelain") == status_before
    assert dirty.read_text(encoding="utf-8") == "unchanged by Docker\n"

    before = state.read_bytes()
    replay = run_cli("report", "--state", state, "--format", "json")
    reviewed, = json.loads(replay.stdout)["failures"]
    assert replay.returncode == 0 and reviewed["fix_status"] == "candidate" and reviewed["candidate"] == review
    markdown = run_cli("report", "--state", state, "--format", "markdown")
    assert markdown.returncode == 0 and "    +    return cents >= 5000" in markdown.stdout
    repeated = run_cli("propose-patch", "--state", state, "--repo", repo, "--format", "json")
    assert repeated.returncode == 0 and json.loads(repeated.stdout)["candidate"] == review
    assert state.read_bytes() == before

    with sqlite3.connect(state) as connection:
        connection.execute("UPDATE patch_candidates SET patch = ? WHERE id = ?", (b"damaged artifact", review["id"]))
    connection.close()
    with pytest.raises(CheckpointError, match="digest"):
        store.load_candidate_patch(review["id"])


def _probe(tmp_path, source):
    repo = tmp_path / "probe"
    repo.mkdir()
    git(repo, "init", "--quiet", "--template=")
    (repo / "test_probe.py").write_text(source, encoding="utf-8")
    git(repo, "add", "test_probe.py")
    git(repo, "commit", "--quiet", "-m", "Add trusted runner test fixture")
    return repo, git(repo, "rev-parse", "HEAD")


def _trial(repo, revision, backend, image, *, profile=DEFAULT_PROFILE, timeout=15):
    action = Invocation(
        id="action-" + "a" * 24, role="baseline", ordinal=1, revision=revision, profile_id=profile.id,
        selection=Selection(node_id="test_probe.py::test_probe"), timeout_seconds=timeout, expected="observe",
    )
    archive, omitted = seed_archive(repo, action, None)
    return _execute(backend, action, profile, image, 1, timeout, archive, omitted)


def test_real_containers_do_not_share_temporary_files_or_host_inputs(docker_runner, tmp_path, monkeypatch):
    backend, image = docker_runner
    monkeypatch.setenv("CI_AGENT_SYNTHETIC_HOST_SECRET", "synthetic-value")
    repo, revision = _probe(tmp_path, """
import os
from pathlib import Path

def test_probe():
    assert os.getuid() != 0
    assert 'CI_AGENT_SYNTHETIC_HOST_SECRET' not in os.environ
    assert not Path('host_checkout_only.txt').exists()
    assert not Path('.git').exists()
    assert not Path('/var/run/docker.sock').exists()
    assert set(os.listdir('/sys/class/net')) == {'lo'}
    marker = Path('/tmp/fixture-marker')
    assert not marker.exists()
    marker.write_text('temporary')
""")
    (repo / "host_checkout_only.txt").write_text("not committed", encoding="utf-8")
    for _ in range(2):
        result = _trial(repo, revision, backend, image)
        assert result.status == "passed", result.model_dump()
        assert result.cleanup_complete


def test_real_feature_profile_varies_only_the_approved_setting(docker_runner, tmp_path):
    backend, image = docker_runner
    repo, revision = _probe(tmp_path, """
import os

def test_probe():
    assert os.environ['CI_AGENT_FEATURE_FLAG'] == '1'
""")
    variant = RunnerProfile(
        id="with-feature", runtime=DEFAULT_PROFILE.runtime, dependencies=DEFAULT_PROFILE.dependencies, settings="feature-enabled",
    )
    without = _trial(repo, revision, backend, image)
    with_feature = _trial(repo, revision, backend, image, profile=variant)
    assert (without.status, with_feature.status) == ("failed", "passed"), (without, with_feature)
    assert (without.revision, without.image_id, without.selected) == (with_feature.revision, with_feature.image_id, with_feature.selected)


def test_real_dependency_collection_failure_is_distinct_from_missing_runner(docker_runner, tmp_path):
    backend, image = docker_runner
    repo, revision = _probe(tmp_path, "import ci_agent_fixture_dependency_missing\n\ndef test_probe():\n    pass\n")
    result = _trial(repo, revision, backend, image)
    assert result.status == "failed" and result.failure_signatures, result.model_dump_json(indent=2)
    assert not result.started and any(item.stage == "collection" and item.outcome == "failed" for item in result.observations)


def test_real_ordered_tests_share_one_pytest_process(docker_runner, tmp_path):
    backend, image = docker_runner
    repo, revision = _probe(tmp_path, """
_enabled = False

def test_predecessor():
    global _enabled
    _enabled = True

def test_probe():
    assert _enabled
""")
    isolated = _trial(repo, revision, backend, image)
    assert isolated.status == "failed", isolated.model_dump()
    selected = ["test_probe.py::test_predecessor", "test_probe.py::test_probe"]
    action = Invocation(
        id="action-" + "b" * 24, role="ordered_control", ordinal=1, revision=revision, profile_id=DEFAULT_PROFILE.id,
        selection=OrderedSelection(node_ids=selected), timeout_seconds=15, expected="observe",
    )
    archive, omitted = seed_archive(repo, action, None)
    result = _execute(backend, action, DEFAULT_PROFILE, image, 1, 15, archive, omitted)
    assert result.status == "passed" and result.started == selected, result.model_dump()


def test_real_output_cap_is_reported_and_container_is_cleaned_up(docker_runner, tmp_path):
    backend, image = docker_runner
    repo, revision = _probe(tmp_path, "def test_probe():\n    print('x' * 350000)\n    assert False\n")
    result = _trial(repo, revision, backend, image)
    assert result.status == "blocked" and result.output_truncated, result.model_dump()
    assert result.cleanup_complete


@pytest.mark.parametrize("cancel", [False, True])
def test_real_timeout_and_cancellation_remove_the_container(docker_runner, tmp_path, cancel):
    _, image = docker_runner
    repo, revision = _probe(tmp_path, "import time\n\ndef test_probe():\n    time.sleep(25)\n")
    config = tmp_path / "control-config"
    config.mkdir()
    cancel_event = threading.Event()

    class ObservedBackend(DockerBackend):
        def execute(self, name, *args):
            self.name = name

            def wait_for_running():
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    state = self._command(["container", "inspect", "--format", "{{.State.Running}}", name], timeout=3)
                    if state.code == 0 and state.stdout.strip() == b"true":
                        cancel_event.set()
                        return
                    time.sleep(0.05)

            probe = threading.Thread(target=wait_for_running, daemon=True) if cancel else None
            if probe:
                probe.start()
            try:
                return super().execute(name, *args)
            finally:
                if probe:
                    probe.join(timeout=4)

    backend = ObservedBackend(config, cancel=cancel_event)
    result = _trial(repo, revision, backend, image, timeout=12 if cancel else 2)
    assert result.status == ("interrupted" if cancel else "timed_out"), result.model_dump()
    assert result.cleanup_complete
    assert backend._command(["container", "inspect", backend.name], timeout=5).code != 0
