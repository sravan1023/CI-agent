"""Authenticated, same-origin, read-only access to investigation history."""

import hmac
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from pydantic import Field, SecretStr, StringConstraints, TypeAdapter

from ci_agent.api.history import History
from ci_agent.integrations.github.models import Number
from ci_agent.investigation.models import StrictRecord


class Viewer(StrictRecord):
    token: SecretStr = Field(min_length=24, max_length=256)
    repositories: list[Number] = Field(min_length=1, max_length=100)


ViewerName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
Viewers = TypeAdapter(Annotated[dict[ViewerName, Viewer], Field(min_length=1, max_length=200)])
credentials = HTTPBasic(realm="CI Agent")


def dashboard_app(database: Path, assets: Path, viewers: dict[str, Viewer]) -> FastAPI:
    def viewer(auth: Annotated[HTTPBasicCredentials, Depends(credentials)]):
        identity = viewers.get(auth.username)
        if not identity or not identity.repositories or not hmac.compare_digest(
            identity.token.get_secret_value().encode(), auth.password.encode()
        ):
            raise HTTPException(401, "Authentication required.", headers={"WWW-Authenticate": 'Basic realm="CI Agent"'})
        return auth.username, identity.repositories

    return history_app(History(database), assets, viewer)


def history_app(history: History, assets: Path, viewer, *, demo: bool = False) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(sqlite3.Error)
    def unavailable(request, error):
        return JSONResponse({"detail": "History is temporarily unavailable."}, status_code=503)

    @app.get("/api/investigations")
    def investigations(
        user=Depends(viewer), repository: str = Query("", pattern=r"^[0-9]{0,19}$"),
        branch: str = Query("", max_length=512), status: str = Query("", max_length=32),
        q: str = Query("", max_length=128), page: int = Query(1, ge=1, le=1000000),
        size: int = Query(10, ge=1, le=50), day: date | None = Query(None),
    ):
        name, scope = user
        return {"viewer": name, "demo": demo, **history.page(scope, repository, branch, status, q, page, size, day=day)}

    @app.get("/api/investigations/{identity}")
    def investigation(identity: str, user=Depends(viewer)):
        name, scope = user
        if not re.fullmatch(r"[1-9][0-9]{0,18}(?:-[1-9][0-9]{0,18}){3}", identity):
            raise HTTPException(404, "Investigation unavailable.")
        record = history.detail(scope, identity)
        if record is None:
            raise HTTPException(404, "Investigation unavailable.")
        return {"viewer": name, "demo": demo, **record}

    if assets.is_dir() and (assets / "index.html").is_file():
        app.mount("/assets", StaticFiles(directory=assets / "assets"), name="assets")

        @app.get("/")
        @app.get("/investigations/{identity}")
        def index(user=Depends(viewer)):
            return FileResponse(assets / "index.html")

    return app
