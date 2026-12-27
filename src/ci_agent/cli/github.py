"""Local commands for the optional GitHub Actions integration."""

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path


def add_github_commands(commands) -> None:
    serve = commands.add_parser("github-serve", help="Receive GitHub Actions workflow webhooks.")
    worker = commands.add_parser("github-worker", help="Process queued GitHub investigations and comment deliveries.")
    report = commands.add_parser("github-report", help="Read the local GitHub investigation queue and reports.")
    for command in (serve, worker, report):
        command.add_argument("--db", required=True, type=Path, help="Path to the GitHub work database.")
    for command in (serve, worker):
        command.add_argument("--config", required=True, type=Path, help="Path to the operator enrollment JSON.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    worker.add_argument("--once", action="store_true", help="Process one available work item and exit.")
    report.add_argument("--limit", type=int, default=50, help="Number of most recent records to show.")
    report.add_argument("--before", type=int, default=2**63 - 1, help="Show records with IDs before this cursor.")
    report.add_argument("--format", choices=("json", "markdown"), default="json")


def _bounded(path: Path, limit: int) -> bytes:
    try:
        if not path.is_file():
            raise OSError
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if not data or len(data) > limit:
            raise ValueError
        return data
    except (OSError, ValueError):
        raise ValueError("Could not read a bounded integration configuration or key file.") from None


def github_command(args: argparse.Namespace) -> int:
    from ci_agent.integrations.github.models import GitHubPolicy
    from ci_agent.integrations.github.store import GitHubStore

    try:
        if args.command == "github-report":
            if not 1 <= args.limit <= 200 or not 1 <= args.before <= 2**63 - 1 or not args.db.is_file():
                raise ValueError("The queue database or pagination arguments are invalid.")
            rows = GitHubStore(args.db, initialize=False).records(limit=args.limit, before=args.before)
            if args.format == "json":
                print(json.dumps(rows, indent=2))
            else:
                for item in reversed(rows):
                    if item["report"]:
                        print(item["report"]["preview"] + "\n")
            return 0
        try:
            policy = GitHubPolicy.model_validate_json(_bounded(args.config, 256 * 1024))
        except ValueError:
            raise ValueError("Could not read valid GitHub enrollment configuration.") from None
        store = GitHubStore(args.db)
        if args.command == "github-serve":
            import uvicorn

            from ci_agent.api.github import github_app

            secret = os.environ.get("CI_AGENT_GITHUB_WEBHOOK_SECRET", "").encode()
            uvicorn.run(github_app(store, policy, secret), host=args.host, port=args.port, access_log=False)
            return 0
        from ci_agent.integrations.github.client import GitHubClient
        from ci_agent.integrations.github.worker import GitHubWorker

        key_file = os.environ.get("CI_AGENT_GITHUB_KEY_FILE")
        if not key_file:
            raise ValueError("Set CI_AGENT_GITHUB_KEY_FILE to the GitHub App private key path.")
        client = GitHubClient(policy.app_id, _bounded(Path(key_file), 64 * 1024))
        worker = GitHubWorker(store, policy, client)
        try:
            if args.once:
                worker.run_once()
            else:
                while True:
                    if not worker.run_once():
                        time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            client.close()
        return 0
    except ModuleNotFoundError:
        raise ValueError("Install the project with the github extra to run this command.") from None
    except sqlite3.Error:
        raise ValueError("Could not access the GitHub work database.") from None
