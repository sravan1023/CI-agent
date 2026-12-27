"""Bounded GitHub REST access using repository-scoped App credentials."""

import io
import json
import time
import zipfile
import zlib
from datetime import datetime
from urllib.parse import urlsplit

import httpx
import jwt
from pydantic import ValidationError

from ci_agent.ai.provider import unique_json_fields
from ci_agent.analysis import MAX_LOG_BYTES, MAX_REPORT_BYTES
from ci_agent.integrations.github.models import Job, JobInput, PullRequest, RunKey, WorkflowRun

_API = "https://api.github.com"
_VERSION = "2026-03-10"
_PAGES = 10
_META_LIMIT = 2 * 1024 * 1024


class GitHubError(ValueError):
    def __init__(self, message: str, *, code: int | None = None, retryable: bool = False, delay: float = 0):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.delay = delay


class GitHubClient:
    def __init__(self, app_id: int, private_key: bytes, *, transport=None, clock=time.time, sleep=time.sleep):
        self.app_id = app_id
        self._key = private_key
        self.clock, self.sleep = clock, sleep
        self._tokens = {}
        self._http = httpx.Client(transport=transport, timeout=8, trust_env=False, follow_redirects=False)

    def close(self) -> None:
        self._http.close()

    def _send(self, method, url, *, token=None, data=None, limit=_META_LIMIT, redirect=False):
        headers = {"Accept-Encoding": "identity"}
        if token is not None:
            headers.update({
                "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": _VERSION,
            })
        for attempt in range(3 if method in {"GET", "PATCH"} else 1):
            try:
                deadline = time.monotonic() + 20
                with self._http.stream(method, url, headers=headers, json=data) as response:
                    code = response.status_code
                    if redirect and code == 302:
                        return response.headers.get("Location", "")
                    if 200 <= code < 300:
                        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                            raise GitHubError("GitHub returned an unsupported HTTP content encoding.")
                        body = bytearray()
                        for chunk in response.iter_bytes(chunk_size=65536):
                            if time.monotonic() >= deadline:
                                raise GitHubError("The GitHub API response exceeded its time limit.", retryable=True)
                            if len(body) + len(chunk) > limit:
                                raise GitHubError("The GitHub response exceeded its size limit.")
                            body.extend(chunk)
                        return bytes(body)
                    retry_after = response.headers.get("Retry-After", "")
                    delay = min(int(retry_after), 86400) if retry_after.isascii() and retry_after.isdigit() and len(retry_after) <= 8 else 0
                    limited = code == 429 or (code == 403 and (retry_after or response.headers.get("X-RateLimit-Remaining") == "0"))
                    error = GitHubError(
                        f"GitHub returned HTTP {code}.", code=code, retryable=bool(limited or code in {408, 500, 502, 503, 504}),
                        delay=delay or (60 if limited else 0),
                    )
            except GitHubError as exc:
                error = exc
            except httpx.InvalidURL:
                raise GitHubError("GitHub provided an invalid request location.") from None
            except (httpx.TransportError, httpx.DecodingError):
                error = GitHubError("Could not complete the GitHub request.", retryable=True)
            if not error.retryable or error.delay > 4 or attempt == (2 if method in {"GET", "PATCH"} else 0):
                raise error
            self.sleep(max(error.delay, 0.25 * 2**attempt))
        raise AssertionError("The GitHub request budget was exhausted.")

    @staticmethod
    def _decode(body):
        try:
            return json.loads(body, object_pairs_hook=unique_json_fields)
        except (ValueError, RecursionError):
            raise GitHubError("GitHub returned malformed JSON.") from None

    def _token(self, key: RunKey, publish: bool) -> str:
        cache_key = key.installation_id, key.repository_id, publish
        now = int(self.clock())
        cached = self._tokens.get(cache_key)
        if cached and now < cached[1]:
            return cached[0]
        try:
            assertion = jwt.encode({"iat": now - 30, "exp": now + 300, "iss": str(self.app_id)}, self._key, algorithm="RS256")
        except (ValueError, TypeError, jwt.PyJWTError):
            raise GitHubError("Could not authenticate the configured GitHub App.") from None
        response = self._decode(self._send(
            "POST", f"{_API}/app/installations/{key.installation_id}/access_tokens", token=assertion,
            data={"repository_ids": [key.repository_id], "permissions": {
                "actions": "read", "pull_requests": "write" if publish else "read",
            }},
        ))
        try:
            token = response["token"]
            expires = datetime.fromisoformat(response["expires_at"]).timestamp()
            if not isinstance(token, str) or not token.isascii() or not token.isprintable() or " " in token or not token or expires <= now:
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            raise GitHubError("GitHub returned an invalid installation credential.") from None
        self._tokens[cache_key] = (token, expires - 60)
        if len(self._tokens) > 200:
            self._tokens = {cache: item for cache, item in self._tokens.items() if item[1] > now}
        return token

    def _json(self, key, slug, path, *, method="GET", data=None, publish=False):
        token = self._token(key, publish)
        return self._decode(self._send(method, f"{_API}/repos/{slug}/{path}", token=token, data=data))

    def _list(self, key, slug, path, field=None, *, publish=False):
        for page in range(1, _PAGES + 1):
            payload = self._json(key, slug, f"{path}?per_page=100&page={page}", publish=publish)
            items = payload.get(field) if field and isinstance(payload, dict) else payload
            if not isinstance(items, list) or len(items) > 100 or not all(isinstance(item, dict) for item in items):
                raise GitHubError("GitHub returned an invalid paginated response.")
            yield from items
            count = payload.get("total_count") if isinstance(payload, dict) else None
            if len(items) < 100 or (type(count) is int and page * 100 >= count):
                return
        raise GitHubError("GitHub results exceeded the pagination limit.")

    def discover(self, key: RunKey, slug: str) -> list[JobInput]:
        attempt = f"actions/runs/{key.run_id}/attempts/{key.attempt}"
        try:
            run = WorkflowRun.model_validate(self._json(key, slug, attempt))
            expected = (key.run_id, key.attempt, key.workflow_id, key.repository_id, "completed", "failure")
            actual = (run.id, run.run_attempt, run.workflow_id, run.repository.id if run.repository else None, run.status, run.conclusion)
            if actual != expected:
                raise GitHubError("GitHub did not confirm the enrolled failed run attempt.")
            jobs = [Job.model_validate(item) for item in self._list(key, slug, f"{attempt}/jobs", "jobs")]
        except ValidationError:
            raise GitHubError("GitHub returned invalid workflow or job metadata.") from None
        if any(job.run_id != key.run_id or job.run_attempt not in {None, key.attempt} for job in jobs):
            raise GitHubError("GitHub returned a job outside the requested run attempt.")
        return [JobInput(run=run, job=job) for job in jobs if job.status == "completed" and job.conclusion == "failure"]

    def _download(self, key, slug, path, limit):
        location = self._send("GET", f"{_API}/repos/{slug}/{path}", token=self._token(key, False), limit=limit, redirect=True)
        if isinstance(location, bytes):
            return location
        try:
            parsed = urlsplit(location)
            host = parsed.hostname or ""
            allowed = parsed.scheme == "https" and host.endswith((".actions.githubusercontent.com", ".blob.core.windows.net"))
            allowed = allowed and parsed.username is None and parsed.password is None and parsed.port in {None, 443}
        except ValueError:
            allowed = False
        if not allowed:
            raise GitHubError("GitHub provided an unsupported evidence download location.")
        return self._send("GET", location, limit=limit)

    def inputs(self, key: RunKey, slug: str, job: Job) -> tuple[bytes | None, bytes | None, list[str]]:
        notes = []
        log = report = None
        try:
            log = self._download(key, slug, f"actions/jobs/{job.id}/logs", MAX_LOG_BYTES)
        except GitHubError as error:
            notes.append(f"Job log unavailable. {error}")
        expected = f"ci-agent-junit-{key.attempt}-{job.id}"
        try:
            artifacts = [item for item in self._list(key, slug, f"actions/runs/{key.run_id}/artifacts", "artifacts") if item.get("name") == expected]
            live = [item for item in artifacts if item.get("expired") is False and type(item.get("id")) is int and item["id"] > 0]
            if len(live) == 1 and len(artifacts) == 1:
                data = self._download(key, slug, f"actions/artifacts/{live[0]['id']}/zip", MAX_REPORT_BYTES)
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    entries = archive.infolist()
                    if (len(entries) != 1 or entries[0].filename != "junit.xml" or entries[0].file_size > MAX_REPORT_BYTES
                            or entries[0].compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}):
                        raise GitHubError("The JUnit artifact must contain one bounded junit.xml file.")
                    with archive.open(entries[0]) as stream:
                        report = stream.read(MAX_REPORT_BYTES + 1)
                        if len(report) > MAX_REPORT_BYTES:
                            raise GitHubError("The JUnit report exceeded its input limit.")
            elif artifacts:
                notes.append("The attempt-specific JUnit artifact is expired or ambiguous.")
        except GitHubError as error:
            notes.append(f"JUnit artifact unavailable. {error}")
        except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, OSError, EOFError, ValueError):
            notes.append("The JUnit artifact could not be read as a ZIP archive.")
        return log, report, notes

    def pull_request(self, key: RunKey, slug: str, number: int) -> PullRequest:
        try:
            return PullRequest.model_validate(self._json(key, slug, f"pulls/{number}"))
        except ValidationError:
            raise GitHubError("GitHub returned invalid pull request metadata.") from None

    def comments(self, key, slug, number):
        return self._list(key, slug, f"issues/{number}/comments", publish=True)

    def write_comment(self, key, slug, number, body, *, comment_id=None) -> int:
        path = f"issues/comments/{comment_id}" if comment_id is not None else f"issues/{number}/comments"
        response = self._json(key, slug, path, method="PATCH" if comment_id is not None else "POST", data={"body": body}, publish=True)
        identifier = response.get("id") if isinstance(response, dict) else None
        if type(identifier) is not int or identifier < 1 or (comment_id is not None and identifier != comment_id):
            raise GitHubError("GitHub did not return the expected comment identity.", retryable=True)
        return identifier
