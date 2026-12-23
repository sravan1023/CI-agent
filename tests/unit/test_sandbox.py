import json

import pytest

from ci_agent.sandbox.actions import TestInvocation as Invocation, TestSelection as Selection
from ci_agent.sandbox.docker_backend import DockerBackend, DockerOutput
from ci_agent.sandbox.results import ExperimentResult
from ci_agent.sandbox.runner import _record_result
from ci_agent.sandbox.snapshot import SnapshotError, safe_path, selectors

NODE = "tests/test_sample.py::test_sample"
IMAGE = "sha256:" + "a" * 64
MARKER = "CI_AGENT_RESULT_unit:"


def action():
    return Invocation(
        id="action-" + "a" * 24, role="baseline", ordinal=1, revision="a" * 40,
        profile_id="pytest-default", selection=Selection(node_id=NODE), timeout_seconds=5, expected="original_failure",
    )


def classify(output):
    trial = action()
    result = ExperimentResult(
        action_id=trial.id, invocation=1, revision=trial.revision, profile_id=trial.profile_id,
        image_id=IMAGE, role=trial.role, status="blocked", duration_seconds=0, selected=[NODE],
    )
    _record_result(result, trial, output, MARKER)
    return result


@pytest.mark.parametrize("path", ["../test.py", "x/.git/config", r"x\test.py", "/tmp/test.py", "-x.py"])
def test_paths_cannot_escape_or_supply_options(path):
    assert not safe_path(path)
    trial = action().model_copy(update={"selection": Selection(node_id=f"{path}::test_sample")})
    with pytest.raises(SnapshotError):
        selectors(trial)


def test_only_actual_matching_pytest_call_can_pass():
    report = dict(exit_code=0, collected=[NODE], started=[NODE], observations=[
        {"node_id": NODE, "stage": "call", "outcome": "passed"},
    ], truncated=False)
    result = classify(DockerOutput(0, (MARKER + json.dumps(report)).encode()))
    assert result.status == "passed" and result.started == [NODE]
    assert classify(DockerOutput(0, b"1 passed\n")).status == "blocked"
    missing = classify(DockerOutput(125, (MARKER + '{"runner_error": true}').encode()))
    assert missing.status == "blocked" and missing.prerequisite_failure
    entrypoint = classify(DockerOutput(2, stderr=b"can't open file '/opt/ci-runner/runner.py'"))
    assert entrypoint.status == "blocked" and entrypoint.prerequisite_failure
    report["observations"][0]["outcome"] = "skipped"
    assert classify(DockerOutput(0, (MARKER + json.dumps(report)).encode())).status == "blocked"
    report["observations"] = []
    report["collected"] = report["started"] = []
    assert classify(DockerOutput(0, (MARKER + json.dumps(report)).encode())).status == "blocked"


def test_output_cap_and_timeout_do_not_create_success_evidence():
    stopped = classify(DockerOutput(0, b"1 passed", timed_out=True))
    assert stopped.status == "timed_out"
    capped = classify(DockerOutput(0, b"1 passed", truncated=True))
    assert capped.status == "blocked" and capped.output_truncated


def test_configuration_locks_down_local_docker_arguments(monkeypatch):
    backend = object.__new__(DockerBackend)
    intercepted = []

    def command(args, timeout, data, **options):
        intercepted.append((args, data, options))
        return DockerOutput(0)

    monkeypatch.setattr(backend, "_command", command)
    backend.execute("fixture-name", IMAGE, MARKER, [NODE], b"archive", 5, "default")
    arguments, archive, options = intercepted[0]
    assert archive == b"archive" and options["cancellable"]
    assert {"--network=none", "--read-only", "--user=65532:65532", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pull=never", "--pids-limit=64"} <= set(arguments)
    assert {"--mount", "--volume", "--privileged", "--use-api-socket"}.isdisjoint(arguments)
    assert arguments[-1] == NODE
