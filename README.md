# CI Agent

The goal of CI Agent is to use AI to help developers answer two questions when a build fails. What caused the failure, and does the proposed fix work?

**Status** — CI Agent reads saved GitHub Actions and pytest logs locally. It ranks likely fault locations, runs approved experiments in Docker, and reports which causes the evidence supports. It can propose a patch for a confirmed Python source change and check whether that patch fixes the failure without introducing a regression.

## What an investigation might look like

A store offers free shipping on orders of $50 or more. After a small change, a test fails for an order of exactly $50. Orders a cent above or below the cutoff still behave as expected.

The agent’s job would be to trace the failure to a change in the shipping rule. “At least $50” became “more than $50.” To check that explanation, it would undo just that change, rerun the test, then put the change back and see whether the failure returns.

That still leaves a second question. Does the proposed fix work for other orders too? Giving everyone free shipping would pass the $50 test and break the $49.99 case.

## What the report should tell you

- What failed and which change appears responsible
- What the agent tried and what happened each time
- Which checks the proposed fix passed, failed, or couldn’t run

If the evidence is inconclusive, the report should say what’s still unknown and suggest the next thing to check.

## Try it

Use Python 3.12 or newer in a virtual environment.

```sh
python -m pip install ".[test]"
ci-debug analyze --log tests/fixtures/shipping/actions.log
python -m pytest
```

Use `--report` to include a pytest JUnit XML file and `--format json` for structured output. Exit code `0` means the analysis completed, even when CI failed. Code `1` means the analysis recovered partial results. Code `2` indicates invalid usage or an unreadable required log.

To include committed source and changes, pass a local Git repository and the tested commit. Replace the bracketed values with your paths and commit.

~~~sh
ci-debug analyze --log <saved-log> --repo <local-repo> --revision <tested-commit>
~~~

Use `--base` to choose a comparison commit. Otherwise the CLI uses a PR base recorded in the log or the first parent of the selected commit. With no reported or supplied tested commit, local HEAD is available for exploration.

Add `--hypothesize scripted` to the shipping example to try the offline hypothesis demo. For remote hypotheses, use `--hypothesize openai --model <model-id>` with `OPENAI_API_KEY` and `CI_AGENT_REMOTE_REPOS`. Set the latter to a JSON array of absolute Git checkout roots you allow to share redacted excerpts with OpenAI.

Add `--plan` to preview an ordered set of experiments. Use `--plan-state <file>` to save the plan, then `ci-debug plan --state <file>` to inspect its checkpoint.

For an approved plan, use `ci-debug run-plan --state <file> --repo <local-repo> --image <local-image-id>`. Build the fixture runner from `docker/` and use its local image ID. The command records the observed test outcomes in the checkpoint.

Use `ci-debug investigate` with the same options to run the plan and assess the results. Reopen the assessment with `ci-debug report --state <file>`. Add `--format markdown` for a Markdown report.

For a confirmed cause in the shipping demo, run `ci-debug propose-patch --state <file> --repo <local-repo>`. The command saves a candidate for review and leaves your checkout untouched. For other supported Python source changes, select `--provider openai --model <model-id>` with the same remote repository allowlist used for hypotheses.

To check a saved candidate, build the runner image from `docker/` and pass its local image ID to `ci-debug validate --state <file> --repo <local-repo> --candidate <candidate-id> --image <local-image-id>`. The report shows whether the failing test recovered and which regression checks ran. Older checkpoints can use `--runs 10` to approve the full set of paired checks.

The optional GitHub integration queues failed Actions jobs from enrolled repositories. Install `.[github]` to use `ci-debug github-serve`, `ci-debug github-worker`, and `ci-debug github-report`. The webhook and worker share a local SQLite database. PR summaries stay in preview unless the operator enables publication for that repository.

## Explore the dashboard

With the Python environment above and Node.js 24, run the demo from the project root.

```sh
npm --prefix dashboard ci
npm --prefix dashboard run build
python dashboard/demo.py
```

Open [the local demo](http://127.0.0.1:8012), choose the first **Shipping rules** job, and open the candidate’s failed **Related tests** check. The sample data shows why a fix that passes the $50 test still gets rejected.

To view your own GitHub history, set `CI_AGENT_DASHBOARD_VIEWERS` to a JSON map such as `{"alex":{"token":"<random-token>","repositories":[17]}}`. Use a unique random token of at least 24 characters per viewer and the numeric GitHub repository IDs they can access. Run `ci-debug dashboard --db <worker-database>` and sign in at [the local dashboard](http://127.0.0.1:8011) with the viewer name and token. Keep this read-only service on localhost.
