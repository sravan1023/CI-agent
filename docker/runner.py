"""Trusted image entry point for one bounded test or validation check."""

import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

PROJECT = Path("/work/project")
FULFILLED_REPORT_LIMIT = 120 * 1024
EVENT_LIMIT = 384
TOOLS = {
    "--ci-lint": ["/usr/local/bin/ruff", "check", "--isolated", "--no-cache", "--ignore-noqa", "--output-format=concise"],
    "--ci-typecheck": [
        "/usr/local/bin/python", "-IB", "-m", "mypy", "--config-file=", "--no-incremental", "--cache-dir=/dev/null",
        "--check-untyped-defs", "--no-pretty", "--no-color-output", "--no-error-summary", "--show-column-numbers",
    ],
}


class Recorder:
    def __init__(self):
        self.collected = []
        self.started = []
        self.observations = []
        self.truncated = False

    def append(self, items, value):
        if len(items) >= EVENT_LIMIT:
            self.truncated = True
        else:
            items.append(value)

    def pytest_collection_finish(self, session):
        self.truncated |= len(session.items) > EVENT_LIMIT
        self.collected = [item.nodeid for item in session.items[:EVENT_LIMIT]]

    def pytest_runtest_logstart(self, nodeid, location):
        self.append(self.started, nodeid)

    def pytest_runtest_logreport(self, report):
        expected_failure = getattr(report, "wasxfail", None)
        self.append(self.observations, {
            "node_id": report.nodeid, "stage": report.when,
            "outcome": "skipped" if expected_failure else report.outcome,
            "reason": str(expected_failure or report.longrepr)[:500] if report.skipped or expected_failure else None,
        })

    def pytest_collectreport(self, report):
        if report.failed or report.skipped:
            self.append(self.observations, {
                "node_id": report.nodeid, "stage": "collection", "outcome": report.outcome,
                "reason": str(report.longrepr)[:500] if report.skipped else None,
            })


def stage_input():
    PROJECT.mkdir()
    seen = set()
    total = 0
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for item in archive:
            parts = item.name.split("/")
            total += item.size
            if (
                not item.isfile() or item.name in seen or len(seen) >= 2048 or total > 16 * 1024 * 1024
                or any(part.lower() in {"", ".", "..", ".git"} for part in parts)
            ):
                raise ValueError("Invalid snapshot member.")
            archive.extract(item, PROJECT, filter="data")
            seen.add(item.name)


def check_source(marker, operation, paths):
    if len(paths) != 1 or not paths[0].endswith(".py"):
        raise ValueError("Expected one Python source file.")
    path = Path(paths[0])
    if path.is_absolute() or ".." in path.parts or not path.is_file():
        raise ValueError("Expected a source file in the staged snapshot.")
    status = subprocess.run([*TOOLS[operation], "--", paths[0]], check=False).returncode
    print("\n" + marker + json.dumps({"tool": operation, "exit_code": status}), flush=True)
    return status


def main():
    marker, *selected = sys.argv[1:]
    output = sys.stdout
    try:
        stage_input()
        os.chdir(PROJECT)
        if selected and selected[0] in TOOLS:
            return check_source(marker, selected[0], selected[1:])

        import pytest

        os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        sys.path.insert(0, str(PROJECT))
        sys.path.insert(1, str(PROJECT / "src"))
        recorder = Recorder()
        status = int(pytest.main(
            ["-q", "-r", "fEsxX", "--color=no", "--rootdir", str(PROJECT), "-c", "/opt/ci-runner/pytest.ini",
             "-p", "no:cacheprovider", "--", *selected], plugins=[recorder],
        ))
    except (ImportError, OSError, tarfile.TarError, ValueError):
        print(marker + json.dumps({"runner_error": True}), file=output, flush=True)
        return 125
    report = json.dumps({
        "exit_code": status, "collected": recorder.collected, "started": recorder.started,
        "observations": recorder.observations, "truncated": recorder.truncated,
    }, ensure_ascii=True)
    if len(report) > FULFILLED_REPORT_LIMIT:
        report = json.dumps({"truncated": True})
    print("\n" + marker + report, file=output, flush=True)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
