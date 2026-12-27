# CI Agent

CI Agent helps you find out why a Python CI job failed and check whether a proposed fix works. It reads saved GitHub Actions and pytest logs, identifies likely sources of failure, and can run targeted checks in Docker.

An investigation shows what failed, which evidence supports the diagnosis, and how the proposed fix fared on the original test and related checks. When the evidence is inconclusive, the report says what’s still unknown.

## Try it locally

From the repository root, use a virtual environment with Python 3.12 or newer.

```sh
python -m pip install .
ci-debug analyze --log tests/fixtures/shipping/actions.log
```

The sample log shows a failing test for free shipping on a $50 order. To inspect your own failure, pass your saved log to `--log`. Add `--repo` and `--revision` to include source from the commit CI tested.

## Dashboard demo

With the same Python environment and Node.js 24, run these commands from the repository root.

```sh
python -m pip install ".[github]"
npm --prefix dashboard ci
npm --prefix dashboard run build
python dashboard/demo.py
```

Open the first **Shipping rules** investigation and select the candidate’s failed **Related tests** check [Open the local demo](http://127.0.0.1:8012).

The demo uses sample data. For CI jobs from enrolled repositories, the optional GitHub integration can collect failed jobs and prepare pull request summaries. See `ci-debug --help` for the available commands.
