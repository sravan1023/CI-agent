"""FastAPI webhook intake for enrolled GitHub Actions workflows."""

import hmac
import json
import re
import sqlite3

from fastapi import FastAPI, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from ci_agent.ai.provider import unique_json_fields
from ci_agent.integrations.github.models import Delivery, GitHubPolicy, RunKey
from ci_agent.integrations.github.store import GitHubStore

MAX_DELIVERY = 1024 * 1024


def github_app(store: GitHubStore, policy: GitHubPolicy, secret: bytes) -> FastAPI:
    if not secret:
        raise ValueError("Set the GitHub webhook secret before serving requests.")
    app = FastAPI(title="CI Agent GitHub intake", docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/webhooks/github")
    async def webhook(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_DELIVERY:
                raise HTTPException(413, "Delivery exceeds the intake limit.")
            body.extend(chunk)
        signature = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.digest(secret, bytes(body), "sha256").hex()
        if not re.fullmatch(r"sha256=[0-9a-f]{64}", signature) or not hmac.compare_digest(signature, expected):
            raise HTTPException(401, "Invalid delivery signature.")
        if request.headers.get("X-GitHub-Event") != "workflow_run":
            return Response(status_code=204)
        delivery_id = request.headers.get("X-GitHub-Delivery", "")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,100}", delivery_id):
            raise HTTPException(400, "Invalid delivery identity.")
        try:
            payload = json.loads(body, object_pairs_hook=unique_json_fields)
            if not isinstance(payload, dict):
                raise ValueError
            if payload.get("action") != "completed":
                return Response(status_code=204)
            delivery = Delivery.model_validate(payload)
        except (ValueError, RecursionError):
            raise HTTPException(400, "Invalid workflow delivery.") from None
        run = delivery.workflow_run
        repository, installation = delivery.repository.id, delivery.installation.id
        if not policy.enrollment(repository, installation, run.workflow_id):
            raise HTTPException(403, "The repository and workflow are outside the enrolled installation.")
        if run.repository and run.repository.id != repository:
            raise HTTPException(400, "Inconsistent repository identity.")
        if run.status != "completed" or run.conclusion != "failure":
            return Response(status_code=204)
        try:
            await run_in_threadpool(store.accept, delivery_id, RunKey(
                repository_id=repository, installation_id=installation, workflow_id=run.workflow_id,
                run_id=run.id, attempt=run.run_attempt,
            ))
        except sqlite3.Error:
            raise HTTPException(503, "The work queue is temporarily unavailable.") from None
        return Response(status_code=202)

    return app
