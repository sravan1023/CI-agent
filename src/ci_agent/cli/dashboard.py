"""Serve the built dashboard against an existing GitHub work database."""

import os
from pathlib import Path


def add_dashboard_command(commands):
    command = commands.add_parser("dashboard", help="Serve the read-only investigation dashboard.")
    command.add_argument("--db", type=Path, required=True, help="Existing GitHub work database.")
    command.add_argument("--assets", type=Path, default=Path("dashboard/dist"), help="Built dashboard directory.")
    command.add_argument("--port", type=int, default=8011)


def serve_dashboard(args):
    try:
        import uvicorn

        from ci_agent.api.dashboard import Viewers, dashboard_app
    except ModuleNotFoundError:
        raise ValueError("Install the github extra to run the dashboard.") from None
    if not args.db.is_file():
        raise ValueError("Select an existing GitHub work database with --db.")
    if not (args.assets / "index.html").is_file() or not (args.assets / "assets").is_dir():
        raise ValueError("Build the dashboard with npm run build in dashboard/ or provide --assets.")
    try:
        viewers = Viewers.validate_json(os.environ.get("CI_AGENT_DASHBOARD_VIEWERS", ""))
    except ValueError:
        raise ValueError("Set CI_AGENT_DASHBOARD_VIEWERS to a JSON map of viewer tokens and repository IDs.") from None
    uvicorn.run(dashboard_app(args.db, args.assets, viewers), host="127.0.0.1", port=args.port, access_log=False)
    return 0
