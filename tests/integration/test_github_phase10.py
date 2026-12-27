import asyncio
import hmac
import io
import json
import os
import zipfile

import httpx
import pytest

from ci_agent.api.github import github_app
from ci_agent.api.history import History
from ci_agent.integrations.github.client import GitHubClient
from ci_agent.integrations.github.models import GitHubPolicy, JobReport, RepositoryPolicy
from ci_agent.integrations.github.store import GitHubStore, LEASE_SECONDS
from ci_agent.integrations.github.worker import GitHubWorker
from test_cli import run_cli
from test_repository import SHIPPING, git, shipping

SHA = "a" * 40
REPO = "store/shipping"
SECRET = b"test-only webhook material"


def run(attempt=1, *, sha=SHA, conclusion="failure", fork=False, pr=True):
    head = {"sha": sha, "repo": {"id": 31 if fork else 17}}
    return {
        "id": 25, "run_attempt": attempt, "workflow_id": 22, "status": "completed", "conclusion": conclusion,
        "head_sha": sha, "event": "pull_request" if pr else "push", "head_repository": head["repo"],
        "repository": {"id": 17}, "head_branch": "shipping", "pull_requests": [
            {"number": 7, "head": head, "base": {"sha": "b" * 40, "repo": {"id": 17}}},
        ] if pr else [],
    }


def job(attempt, *, identifier=101, conclusion="failure"):
    return {
        "id": identifier, "run_id": 25, "run_attempt": attempt, "status": "completed", "conclusion": conclusion,
        "name": "python @fixture", "steps": [{"number": 1, "name": "pytest", "conclusion": conclusion}],
    }


def deliver(http, data, identifier="delivery-1", *, valid=True, repository=17):
    payload = json.dumps({"action": "completed", "workflow_run": data, "installation": {"id": 12}, "repository": {"id": repository}}).encode()
    signature = hmac.digest(SECRET if valid else b"unrelated fixture key", payload, "sha256").hex()
    async def send():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=http), base_url="https://intake.test") as client:
            return await client.post("/webhooks/github", content=payload, headers={
                "X-Hub-Signature-256": "sha256=" + signature, "X-GitHub-Event": "workflow_run", "X-GitHub-Delivery": identifier,
            })
    return asyncio.run(send())


def setup(tmp_path, **settings):
    time = [1_800_000_000]
    store = GitHubStore(tmp_path / "queue.sqlite", clock=lambda: time[0])
    policy = GitHubPolicy(app_id=5, bot_user_id=10, repositories=[
        RepositoryPolicy(repository_id=17, installation_id=12, full_name=REPO, workflow_ids=[22], **settings),
    ])
    return store, policy, github_app(store, policy, SECRET), time


class GitHubFixture:
    def __init__(self, runs, jobs, logs):
        self.runs, self.jobs, self.logs = runs, jobs, logs
        self.calls = []
        self.comments = []
        self.artifacts = []
        self.pr = runs[1]["pull_requests"][0] if runs[1]["pull_requests"] else None
        self.drop_created_response = False
        self.fail_discover = 0

    def __call__(self, request):
        path = request.url.path
        self.calls.append((request.method, path))
        if request.url.host == "fixture.actions.githubusercontent.com":
            assert "Authorization" not in request.headers
            identifier = int(path.rsplit("/", 1)[1])
            return httpx.Response(200, content=self.logs[identifier])
        assert request.url.host == "api.github.com"
        assert request.headers["Authorization"].startswith("Bearer ")
        if path.endswith("/access_tokens"):
            scope = json.loads(request.content)
            assert scope["repository_ids"] == [17]
            assert scope["permissions"]["actions"] == "read"
            return httpx.Response(201, json={"token": "synthetic-installation", "expires_at": "2039-01-01T00:00:00Z"})
        if "/attempts/" in path:
            attempt = int(path.split("/attempts/", 1)[1].split("/", 1)[0])
            if self.fail_discover:
                self.fail_discover -= 1
                return httpx.Response(503)
            return httpx.Response(200, json={"jobs": self.jobs[attempt]} if path.endswith("/jobs") else self.runs[attempt])
        if path.endswith("/logs"):
            identifier = int(path.split("/")[-2])
            if identifier not in self.logs:
                return httpx.Response(410)
            return httpx.Response(302, headers={"Location": f"https://fixture.actions.githubusercontent.com/log/{identifier}"})
        if path.endswith("/artifacts"):
            return httpx.Response(200, json={"artifacts": self.artifacts})
        if path.endswith("/zip"):
            identifier = int(path.split("/")[-2])
            return httpx.Response(302, headers={"Location": f"https://fixture.actions.githubusercontent.com/artifact/{identifier}"})
        if path.endswith("/pulls/7"):
            return httpx.Response(200, json=self.pr)
        if path.endswith("/issues/7/comments") and request.method == "GET":
            return httpx.Response(200, json=self.comments)
        if path.endswith("/issues/7/comments") and request.method == "POST":
            self.comments.append({"id": 88, "user": {"id": 10, "type": "Bot"}, "body": json.loads(request.content)["body"]})
            if self.drop_created_response:
                raise httpx.ReadTimeout("fixture response was lost")
            return httpx.Response(201, json={"id": 88})
        if path.endswith("/issues/comments/88") and request.method == "PATCH":
            self.comments[0]["body"] = json.loads(request.content)["body"]
            return httpx.Response(200, json={"id": 88})
        raise AssertionError(f"Unexpected mock request {request.method} {path}")


@pytest.fixture(autouse=True)
def fixture_app_signature(monkeypatch):
    monkeypatch.setattr("ci_agent.integrations.github.client.jwt.encode", lambda *_args, **_kw: "synthetic-app-assertion")


def worker(store, policy, transport, time, **options):
    return GitHubWorker(store, policy, GitHubClient(
        policy.app_id, b"synthetic key input", transport=httpx.MockTransport(transport), clock=lambda: time[0], sleep=lambda _: None,
    ), **options)


def drain(item):
    try:
        while item.run_once():
            pass
    finally:
        item.client.close()


def log(sha=SHA):
    return f"Tested commit: {sha}\n".encode() + (SHIPPING / "actions.log").read_bytes()


def test_intake_replay_attempt_identity_and_unapproved_source(tmp_path, monkeypatch):
    store, policy, http, time = setup(tmp_path, approved_revisions=[SHA], publish=True)
    check = lambda *_a, **_k: pytest.fail("An unapproved revision reached the engine.")
    monkeypatch.setattr("ci_agent.integrations.github.pipeline.run_hypotheses", check)
    monkeypatch.setattr("ci_agent.integrations.github.pipeline.DockerBackend", check)
    assert deliver(http, run(), valid=False).status_code == 401
    assert deliver(http, run(conclusion="success")).status_code == 204
    assert deliver(http, run(), repository=27).status_code == 403
    assert store.records() == []
    first, second = run(fork=True), run(2, fork=True)
    assert deliver(http, second, "rerun-first").status_code == 202
    assert deliver(http, first, "late-original").status_code == 202
    assert deliver(http, first, "late-original").status_code == 202
    assert deliver(http, first, "same-run-new-delivery").status_code == 202
    fake = GitHubFixture({1: first, 2: second}, {
        1: [job(1), job(1, identifier=102, conclusion="success"), job(1, identifier=103)], 2: [job(2)],
    }, {101: log() + b"\npassword=never-persist-raw\n"})
    drain(worker(store, policy, fake, time))
    records = [row for row in store.records() if row["job_id"]]
    assert {(row["attempt"], row["job_id"]) for row in records} == {(1, 101), (1, 103), (2, 101)}
    assert all(not row["report"]["approved"] and row["publication"] == "preview" for row in records)
    assert any("no readable log" in json.dumps(row["report"]) for row in records)
    assert "never-persist-raw" not in store.path.read_bytes().decode(errors="replace")
    assert len([path for method, path in fake.calls if path.endswith("/jobs")]) == 2
    assert not fake.comments


def test_artifact_binding_and_ambiguous_tested_commit(tmp_path):
    store, policy, http, time = setup(tmp_path, approved_revisions=[SHA])
    metadata = run()
    deliver(http, metadata)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("junit.xml", (SHIPPING / "junit.xml").read_bytes())
    other = "c" * 40
    fake = GitHubFixture({1: metadata}, {1: [job(1)]}, {101: log() + f"\nTested commit: {other}\n".encode(), 999: archive.getvalue()})
    fake.artifacts = [{"id": 999, "name": "ci-agent-junit-1-101", "expired": False}]
    drain(worker(store, policy, fake, time))
    report = store.records()[0]["report"]
    assert report["tested_sha"] is None and "ambiguous" in report["preview"]
    assert any("/artifact/999" == path for _, path in fake.calls)


def test_an_unavailable_approved_revision_stays_partial(tmp_path):
    store, policy, http, time = setup(tmp_path, checkout=tmp_path / "absent", approved_revisions=[SHA], publish=True)
    metadata = run()
    deliver(http, metadata)
    fake = GitHubFixture({1: metadata}, {1: [job(1)]}, {101: log()})
    drain(worker(store, policy, fake, time))
    saved = store.records()[0]["report"]
    assert saved["tested_sha"] == SHA and saved["completeness"] == "partial" and not saved["approved"]
    assert "exact tested revision is unavailable" in saved["preview"]


def test_invalid_junit_artifact_preserves_the_log_result(tmp_path):
    store, policy, http, time = setup(tmp_path)
    metadata = run()
    deliver(http, metadata)
    fake = GitHubFixture({1: metadata}, {1: [job(1)]}, {101: log(), 999: b"incomplete archive"})
    fake.artifacts = [{"id": 999, "name": "ci-agent-junit-1-101", "expired": False}]
    drain(worker(store, policy, fake, time))
    report = store.records()[0]["report"]
    assert report["log_available"] and not report["junit_available"] and report["analysis"]["failures"]
    assert "could not be read as a ZIP" in report["preview"]


def test_ambiguous_pull_request_keeps_the_summary_in_preview(shipping, tmp_path):
    repo, parent, failing = shipping
    store, policy, http, time = setup(tmp_path, checkout=repo, approved_revisions=[parent, failing], publish=True)
    metadata = run(sha=failing)
    metadata["pull_requests"].append({**metadata["pull_requests"][0], "number": 8})
    deliver(http, metadata)
    fake = GitHubFixture({1: metadata}, {1: [job(1)]}, {101: log(failing)})
    drain(worker(store, policy, fake, time))
    saved = store.records()[0]
    assert saved["report"]["approved"] and saved["report"]["pull_request"] is None
    assert saved["publication"] == "preview" and not fake.comments


def test_merge_snapshot_is_distinct_from_pull_request_head(shipping, tmp_path):
    repo, parent, head = shipping
    tree = git(repo, "rev-parse", f"{head}^{{tree}}")
    merge = git(repo, "commit-tree", tree, "-p", parent, "-p", head, "-m", "Fixture merge snapshot")
    store, policy, http, time = setup(tmp_path, checkout=repo, approved_revisions=[parent, merge])
    metadata = run(sha=head)
    deliver(http, metadata)
    fake = GitHubFixture({1: metadata}, {1: [job(1)]}, {101: log(merge)})
    drain(worker(store, policy, fake, time))
    saved = store.records()[0]["report"]
    assert saved["approved"] and saved["revision_kind"] == "merge" and saved["pull_request"] == 7
    assert saved["tested_sha"] == merge and saved["head_sha"] == head


def test_worker_reclaims_interrupted_discovery_and_bounds_http_retries(tmp_path):
    store, policy, http, time = setup(tmp_path)
    metadata = run()
    deliver(http, metadata)
    abandoned = store.claim()
    assert store.claim() is None
    time[0] += LEASE_SECONDS + 1
    fake = GitHubFixture({1: metadata}, {1: [job(1)]}, {101: log()})
    fake.fail_discover = 3
    item = worker(store, policy, fake, time)
    assert item.run_once()
    assert not item.run_once()
    assert len([path for _, path in fake.calls if "/attempts/1" in path]) == 3
    assert not store.renew(abandoned)
    time[0] += 5
    drain(item)
    assert len([row for row in store.records() if row["job_id"]]) == 1


def test_publication_reconciles_a_created_comment_after_the_response_is_lost(tmp_path):
    store, policy, http, time = setup(tmp_path, approved_revisions=[SHA], publish=True)
    metadata = run()
    deliver(http, metadata)
    fake = GitHubFixture({1: metadata}, {1: [job(1)]}, {101: log()})
    fake.drop_created_response = True

    def approved(work, *_args):
        return JobReport(repository_id=17, repository=REPO, run_id=25, attempt=1, job_id=work.job.job.id,
                         job_name="shipping", tested_sha=SHA, head_sha=SHA, approved=True, pull_request=7, preview="Safe preview")

    item = worker(store, policy, fake, time, dispatch=approved)
    assert item.run_once() and item.run_once() and item.run_once()
    assert store.records()[0]["publication"] == "pending"
    time[0] += 3
    drain(item)
    saved = store.records()[0]
    assert saved["publication"] == "published" and saved["comment_id"] == 88
    assert saved["report"]["preview"] == "Safe preview"
    assert fake.calls.count(("POST", f"/repos/{REPO}/issues/7/comments")) == 1


def test_github_shipping_replay_matches_cli_and_validates_the_candidate(shipping, tmp_path):
    image = os.environ.get("CI_AGENT_TEST_VALIDATION_IMAGE")
    if not image:
        pytest.skip("Set CI_AGENT_TEST_VALIDATION_IMAGE to the local validation image ID.")
    repo, parent, failing = shipping
    store, policy, http, time = setup(tmp_path, checkout=repo, approved_revisions=[parent, failing], image=image)
    metadata = run(sha=failing, pr=False)
    deliver(http, metadata)
    evidence = log(failing) + b"\nFAILED tests/test_other.py::test_external - AssertionError: external\n"
    fake = GitHubFixture({1: metadata}, {1: [job(1), job(1, identifier=109)]}, {101: evidence})
    drain(worker(store, policy, fake, time))
    saved = next(row["report"] for row in store.records() if row["job_id"] == 101)
    assert saved["tested_sha"] == failing and saved["approved"], saved["diagnostics"]
    assert len(saved["investigation"]["failures"]) == 2
    first, second = saved["investigation"]["failures"]
    assert first["fix_status"] == "verified" and second["diagnosis"] == "inconclusive", saved["preview"]
    assert "verified" in saved["preview"] and r"test\_external" in saved["preview"]
    assert "&#64;fixture" in saved["preview"]
    path = tmp_path / "cli.log"
    path.write_bytes(evidence)
    state = tmp_path / "cli.sqlite"
    prepared = run_cli("analyze", "--log", path, "--repo", repo, "--hypothesize", "scripted", "--plan", "--plan-state", state)
    assert prepared.returncode in {0, 1} and state.is_file(), prepared.stderr
    replay = run_cli("investigate", "--state", state, "--repo", repo, "--image", image, "--format", "json")
    assert replay.returncode == 1, replay.stdout + replay.stderr
    assert first["cause"] == json.loads(replay.stdout)["failures"][0]["cause"]
    displayed = History(store.path).detail([17], "17-25-1-101")
    by_id = {item["id"]: item for item in displayed["failures"]}
    confirmed = by_id[first["failure_id"]]
    assert confirmed["diagnosis"] == "confirmed" and confirmed["fix_status"] == "verified"
    assert confirmed["cause"]["controls"] == first["cause"]["evidence_ids"]
    assert set(confirmed["cause"]["controls"]) <= {run["id"] for run in confirmed["runs"]}
    assert any(run["log"] for run in confirmed["runs"])
    assert any(pair["factor"] == "hunk" for pair in confirmed["comparisons"])
    assert confirmed["candidates"][0]["diff"] == first["candidate"]["display_diff"]
    assert confirmed["validations"][0]["status"] == "verified"
    assert by_id[second["failure_id"]]["diagnosis"] == second["diagnosis"]
    preview = run_cli("github-report", "--db", store.path, "--format", "markdown")
    assert preview.returncode == 0 and r"test\_external" in preview.stdout
