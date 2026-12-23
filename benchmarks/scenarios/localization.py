"""Run the offline development set for fault localization."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ci_agent.analysis import analyze

FIXTURES = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
SHIPPING = FIXTURES / "shipping"


@dataclass(frozen=True)
class Scenario:
    name: str
    repo: Path
    base: str
    revision: str
    log: Path
    expected_path: str


def _git(repo: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ["git", "-c", "user.name=CI Fixture", "-c", "user.email=fixture@example.test",
         "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
        cwd=repo, env=env, capture_output=True, check=True, encoding="utf-8",
    ).stdout.strip()


def create_scenarios(folder: Path) -> list[Scenario]:
    shipping = folder / "shipping"
    result = subprocess.run(
        [sys.executable, SHIPPING / "make_repository.py", shipping],
        capture_output=True, check=True, encoding="utf-8",
    )
    ids = json.loads(result.stdout)
    parent = ids["parent"]
    cases = [Scenario("shipping", shipping, parent, ids["failing"], SHIPPING / "actions.log", "src/shipping.py")]
    edits = [
        ("broken_test", "tests/test_shipping.py", SHIPPING / "broken_test.log", "assert qualifies_for_free_shipping(5000)",
         "assert not qualifies_for_free_shipping(5000)"),
        ("dependency", "requirements.txt", FIXTURES / "dependency.log", "pytest>=8",
         "pytest>=8\nsample-private-package==42"),
        ("configuration", ".github/workflows/tests.yml", FIXTURES / "configuration.log", "      SHIPPING_REGION: test-region\n",
         "      OTHER_REGION: test-region\n"),
    ]
    for name, path, log, old, new in edits:
        repo = folder / name
        _git(folder, "clone", "--quiet", "--no-hardlinks", "--template=", str(shipping.resolve()), str(repo.resolve()))
        _git(repo, "checkout", "--quiet", "--detach", parent)
        target = repo / path
        text = target.read_text(encoding="utf-8")
        if text.count(old) != 1:
            raise ValueError(f"Unable to locate the seeded edit for {name}.")
        target.write_text(text.replace(old, new), encoding="utf-8", newline="\n")
        (repo / "status.txt").write_text("Shipping service online\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "--", path, "status.txt")
        _git(repo, "commit", "--quiet", "-m", f"Seed {name} failure")
        cases.append(Scenario(name, repo, parent, _git(repo, "rev-parse", "HEAD"), log, path))
    return cases


def score(folder: Path) -> dict:
    cases = []
    for scenario in create_scenarios(folder):
        result = analyze(scenario.log, repo=scenario.repo, revision=scenario.revision, base=scenario.base)
        rankings = result.localization.failures
        paths = [item.path for item in rankings[0].suspects] if rankings else []
        cases.append({
            "case": scenario.name, "expected": scenario.expected_path, "ranked": paths,
            "top_1": scenario.expected_path in paths[:1], "top_3": scenario.expected_path in paths[:3],
        })
    return {
        "cases": cases, "total": len(cases),
        "top_1_hits": sum(case["top_1"] for case in cases), "top_3_hits": sum(case["top_3"] for case in cases),
        "top_1_misses": [case["case"] for case in cases if not case["top_1"]],
        "top_3_misses": [case["case"] for case in cases if not case["top_3"]],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, help="Optional parent for temporary fixture repositories.")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="localization-", dir=args.workdir) as folder:
        print(json.dumps(score(Path(folder)), indent=2))
