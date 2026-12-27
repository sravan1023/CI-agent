import asyncio
import json
import time

import httpx
import pytest

from ci_agent.api.dashboard import Viewers, dashboard_app
from ci_agent.integrations.github.models import Job, JobInput, JobReport, RunKey, WorkflowRun
from ci_agent.integrations.github.store import GitHubStore

TOKEN = "local-synthetic-viewer-token"
URL = "/api/investigations"


def add_job(store, repo, job_id, branch, diagnosis, fix):
    key = RunKey(repository_id=repo, installation_id=1, workflow_id=2, run_id=3, attempt=4)
    run = WorkflowRun(id=3, workflow_id=2, run_attempt=4, status="completed", conclusion="failure")
    job = Job(id=job_id, run_id=3, name="Checkout", status="completed", conclusion="failure")
    store.accept(str(repo), key)
    store.discover(store.claim(), [JobInput(run=run, job=job)])
    decision = {"failure_id": "failure-1", "diagnosis": diagnosis, "fix_status": fix}
    if fix != "none":
        decision["candidate"] = {
            "id": "candidate-1", "display_diff": "<script>demo</script>", "patch": "raw-private-diff",
        }
    store.complete(store.claim(), JobReport(
        repository_id=repo, repository=f"store/project-{repo}", run_id=3, attempt=4, job_id=job.id,
        job_name=job.name, branch=branch, tested_sha="a" * 40, completeness="complete",
        analysis={"failures": [{"id": "failure-1", "observations": [], "message": "token=fixture-secret"}]},
        investigation={"failures": [decision]},
    ), False)


@pytest.fixture
def dashboard(tmp_path):
    db = tmp_path / "history.sqlite"
    store = GitHubStore(db)
    now = time.time()
    for repo, diagnosis, fix in [(1, "confirmed", "verified"), (2, "confirmed", "failed"),
                                 (3, "inconclusive", "none"), (4, "blocked", "none"), (5, "confirmed", "none")]:
        updated = now if repo in (1, 4) else now - 60
        store.clock = lambda: updated
        add_job(store, repo, repo + 10, "private" if repo == 2 else "main", diagnosis, fix)
    viewers = Viewers.validate_json(json.dumps({
        "reader": {"token": TOKEN, "repositories": [1, 3, 4, 5]},
        "other": {"token": TOKEN, "repositories": [2]},
    }))
    assets = tmp_path / "dist"
    (assets / "assets").mkdir(parents=True)
    (assets / "index.html").write_text("<main>Dashboard</main>", encoding="utf-8")
    app = dashboard_app(db, assets, viewers)
    before = db.read_bytes()

    def request(path=URL, name="reader", token=TOKEN):
        async def get():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                return await client.get(path, auth=(name, token) if name else None)
        return asyncio.run(get())

    yield request
    assert db.read_bytes() == before


def test_requires_identity_and_filters_before_pagination(dashboard):
    assert dashboard("/", name=None).status_code == 401
    assert dashboard("/investigations/1-3-4-11", name=None).status_code == 401
    assert dashboard(name=None).status_code == 401
    assert dashboard(token="wrong").status_code == 401
    assert dashboard(name="unknown").status_code == 401
    assert dashboard(URL + "/1-3-4-11", name=None).status_code == 401
    assert dashboard(URL + "/2-3-4-12").status_code == 404
    assert dashboard(URL + "/1-3-4-11/artifacts").status_code == 404
    assert dashboard(URL + "?repository=2").json()["items"] == []
    response = dashboard(URL + "?page=2&size=2")
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    assert "private" not in response.text and "project-2" not in response.text
    result = response.json()
    first = dashboard(URL + "?size=2").json()
    assert [item["repository_id"] for item in first["items"]] == ["4", "1"]
    assert [item["repository_id"] for item in result["items"]] == ["5", "3"]
    assert result["counts"] == {"total": 4, "verified": 1, "failed": 0, "confirmed": 2}
    assert dashboard(URL + "?q=checkout&branch=main&status=verified").json()["items"][0]["id"] == "1-3-4-11"
    assert dashboard(URL + "?q=%20MaIn%20&status=verified").json()["items"][0]["id"] == "1-3-4-11"


def test_activity_uses_filtered_history_before_pagination(dashboard):
    current = dashboard(URL + "?size=1").json()
    assert len(current["activity"]) == 7
    assert sum(point["jobs"] for point in current["activity"]) == 4
    assert dashboard(URL + "?repository=2").json()["activity"] == [
        {**point, "jobs": 0} for point in current["activity"]
    ]
    result = dashboard(URL + "?branch=main&status=verified").json()
    assert sum(point["jobs"] for point in result["activity"]) == 1
    oldest_day = current["activity"][0]["day"]
    result = dashboard(URL + f"?branch=main&status=verified&day={oldest_day}").json()
    assert result["items"] == [] and result["counts"]["total"] == 0
    assert sum(point["jobs"] for point in result["activity"]) == 1
    assert dashboard(URL + "?day=2026-02-31").status_code == 422


def test_detail_projects_sanitized_evidence_and_engine_verdicts(dashboard):
    for repo, diagnosis, fix in [(1, "confirmed", "verified"), (2, "confirmed", "failed"),
                                 (3, "inconclusive", "none"), (4, "blocked", "none"), (5, "confirmed", "none")]:
        response = dashboard(URL + f"/{repo}-3-4-{repo + 10}", name="other" if repo == 2 else "reader")
        assert "raw-private-diff" not in response.text and "fixture-secret" not in response.text
        failure, = response.json()["failures"]
        assert (failure["diagnosis"], failure["fix_status"]) == (diagnosis, fix)
        if fix == "none":
            assert not failure["candidates"]
        else:
            assert failure["candidates"][0]["diff"] == "<script>demo</script>"


@pytest.mark.parametrize("viewers", [{}, {"alex": {"token": TOKEN, "repositories": []}},
                                     {"alex": {"token": "short", "repositories": [1]}}])
def test_viewers_require_credentials_and_explicit_scope(viewers):
    with pytest.raises(ValueError):
        Viewers.validate_json(json.dumps(viewers))
