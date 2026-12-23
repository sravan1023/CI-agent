"""Create a disposable Git repository for the shipping regression demo."""

import argparse
import json
import os
import subprocess
from pathlib import Path


def create(destination: Path) -> dict[str, str]:
    destination.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_DATE="2026-01-01T08:00:00Z", GIT_COMMITTER_DATE="2026-01-01T08:00:00Z",
    )

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-c", "user.name=CI Fixture", "-c", "user.email=fixture@example.test",
             "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false", *args],
            cwd=destination, env=env, capture_output=True, check=True, encoding="utf-8",
        )
        return result.stdout.strip()

    def put(path: str, text: str) -> None:
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")

    git("init", "--quiet", "--template=")
    put("README.md", "# Shipping\n\nFree shipping applies to orders of 5,000 cents or more.\n")
    put("src/shipping.py", "def qualifies_for_free_shipping(cents):\n    return cents >= 5000\n")
    put("status.txt", "Shipping service\n")
    put("requirements.txt", "pytest>=8\n")
    put("pyproject.toml", '[project]\nname = "shipping-fixture"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n')
    put(
        ".github/workflows/tests.yml",
        'name: Check shipping\non: [push]\njobs:\n  python-tests:\n    runs-on: ubuntu-latest\n'
        '    env:\n      SHIPPING_REGION: test-region\n'
        '    steps:\n      - uses: actions/setup-python@v6\n        with:\n          python-version: "3.12"\n'
        '      - run: python -m pytest\n',
    )
    put(
        "tests/test_shipping.py",
        "from src.shipping import qualifies_for_free_shipping\n\n\n"
        "def test_below_threshold():\n    assert not qualifies_for_free_shipping(4999)\n\n\n"
        "def test_exact_threshold():\n    assert qualifies_for_free_shipping(5000)\n\n\n"
        "def test_above_threshold():\n    assert qualifies_for_free_shipping(5001)\n",
    )
    git("add", "--all")
    git("commit", "--quiet", "-m", "Implement inclusive shipping threshold")
    parent = git("rev-parse", "HEAD")
    put("src/shipping.py", "def qualifies_for_free_shipping(cents):\n    return cents > 5000\n")
    put("status.txt", "Shipping service online\n")
    git("add", "--all")
    git("commit", "--quiet", "-m", "Change the shipping comparison and status label")
    return {"repo": str(destination.resolve()), "parent": parent, "failing": git("rev-parse", "HEAD")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="New directory for the fixture repository.")
    print(json.dumps(create(parser.parse_args().destination)))
