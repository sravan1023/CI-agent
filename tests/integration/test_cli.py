import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parents[1] / "fixtures"


def run_cli(*arguments):
    name = "ci-debug.exe" if os.name == "nt" else "ci-debug"
    executable = Path(sysconfig.get_path("scripts")) / name
    return subprocess.run([executable, *arguments], capture_output=True, encoding="utf-8", check=False)


@pytest.mark.parametrize(
    "fixture, exit_code, outcome",
    [("shipping/actions.log", 0, "failed"), ("pass.log", 0, "passed"), ("truncated.log", 1, "unknown")],
)
def test_installed_command_returns_json(fixture, exit_code, outcome):
    process = run_cli("analyze", "--log", FIXTURES / fixture, "--format", "json")
    assert process.returncode == exit_code
    assert process.stderr == ""
    result = json.loads(process.stdout)
    assert result["schema_version"] == 1
    assert result["job_outcome"] == outcome


def test_invalid_required_log_fails_on_stderr(tmp_path):
    process = run_cli("analyze", "--log", tmp_path / "missing.log", "--format", "json")
    assert process.returncode == 2
    assert process.stdout == ""
    assert "required log" in process.stderr


def test_local_pytest_log_and_junit_use_different_path_roots(tmp_path):
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    work = tmp_path / "example"
    work.mkdir()
    (work / "test_threshold.py").write_text("def test_threshold():\n    assert 5000 > 5000\n", encoding="utf-8")
    report = work / "junit.xml"
    pytest_run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", f"--junitxml={report}", "test_threshold.py"],
        cwd=work, capture_output=True, check=False,
    )
    assert pytest_run.returncode == 1
    assert 'classname="example.test_threshold"' in report.read_text(encoding="utf-8")
    log = work / "pytest.log"
    log.write_bytes(pytest_run.stdout)
    process = run_cli("analyze", "--log", log, "--report", report, "--format", "json")
    assert process.returncode == 0, process.stdout + process.stderr
    failure, = json.loads(process.stdout)["failures"]
    assert failure["test_id"] == "test_threshold.py::test_threshold"
    observation, = failure["observations"]
    assert {ref["source"] for ref in observation["evidence"]} == {"log", "report"}


@pytest.mark.parametrize("output_format", ["text", "json"])
def test_secrets_are_redacted_in_both_inputs(tmp_path, output_format):
    log_secret = "synthetic-log-secret-123"
    report_secret = "synthetic-report-secret-456"
    log = tmp_path / "ci.log"
    report = tmp_path / "ci.xml"
    log.write_text(
        f"FAILED tests/test_ci.py::test_auth - AssertionError: API_TOKEN={log_secret}\n"
        "1 failed in 0.1s\n", encoding="utf-8",
    )
    report.write_text(
        '<testsuite><testcase classname="tests.test_ci" name="test_auth">'
        f'<failure message="AssertionError: password={report_secret}" />'
        '</testcase></testsuite>', encoding="utf-8",
    )
    process = run_cli("analyze", "--log", log, "--report", report, "--format", output_format)
    assert process.returncode == 1
    assert log_secret not in process.stdout + process.stderr
    assert report_secret not in process.stdout + process.stderr
    assert "[REDACTED]" in process.stdout
