"""Claim GitHub work and deliver previews or approved PR summaries."""

import sqlite3
from threading import Event, Thread

from ci_agent.integrations.github.client import GitHubError
from ci_agent.integrations.github.models import GitHubPolicy
from ci_agent.integrations.github.pipeline import investigate
from ci_agent.integrations.github.store import LEASE_SECONDS, GitHubStore, Work
from ci_agent.investigation.plan_state import CheckpointError


class GitHubWorker:
    def __init__(self, store: GitHubStore, policy: GitHubPolicy, client, *, dispatch=investigate):
        self.store, self.policy, self.client, self.dispatch = store, policy, client, dispatch

    def _publish(self, work, policy) -> None:
        report = work.report
        if (
            not policy.publish or not report or not report.approved or report.tested_sha not in policy.approved_revisions
            or not report.pull_request or report.repository != policy.full_name
        ):
            self.store.finish_publication(work, "preview")
            return
        key, slug, number = work.repo, policy.full_name, report.pull_request
        pull = self.client.pull_request(key, slug, number)
        if (
            pull.number != number or not pull.base.repo or pull.base.repo.id != key.repository_id
            or not pull.head.repo or pull.head.repo.id != key.repository_id or pull.head.sha != report.head_sha
        ):
            self.store.finish_publication(work, "preview", error="The current pull request no longer matches the investigated run.")
            return
        marker = f"<!-- ci-agent:{key.repository_id}:{key.run_id}:{key.attempt}:{report.job_id} -->"
        body = f"{report.preview}\n\n{marker}"
        if len(body.encode("utf-8")) > 60000:
            self.store.finish_publication(work, "preview", error="The complete summary exceeded the publication size limit.")
            return
        matching = []
        for comment in self.client.comments(key, slug, number):
            identity, app = comment.get("user"), comment.get("performed_via_github_app")
            owner = (isinstance(app, dict) and app.get("id") == self.policy.app_id) or (
                self.policy.bot_user_id is not None and isinstance(identity, dict)
                and identity.get("id") == self.policy.bot_user_id and identity.get("type") == "Bot"
            )
            existing = comment.get("body")
            if owner and isinstance(existing, str) and existing.rstrip().endswith(marker):
                comment_id = comment.get("id")
                if type(comment_id) is int and comment_id > 0:
                    matching.append((comment_id, existing))
        if len(matching) > 1:
            self.store.finish_publication(work, "preview", error="Multiple app comments matched the investigation marker.")
            return
        if matching:
            comment_id, existing = matching[0]
            if existing != body and self.store.renew(work):
                self.client.write_comment(key, slug, number, body, comment_id=comment_id)
            self.store.finish_publication(work, "published", comment_id=comment_id)
            return
        if work.create_started:
            raise GitHubError("GitHub has not confirmed the original comment creation request.", retryable=True)
        if self.store.begin_comment(work):
            comment_id = self.client.write_comment(key, slug, number, body)
            self.store.finish_publication(work, "published", comment_id=comment_id)

    def _process(self, work: Work, cancelled: Event) -> None:
        key = work.repo
        policy = self.policy.enrollment(key.repository_id, key.installation_id, key.workflow_id)
        if policy is None:
            self.store.fail(work, "The work item is outside the enrolled installation.", retry=False)
        elif work.stage == "discover":
            self.store.discover(work, self.client.discover(key, policy.full_name))
        elif work.stage == "investigate":
            root = self.store.path.parent / (self.store.path.name + ".checkpoints")
            root.mkdir(exist_ok=True)
            report = self.dispatch(work, policy, self.client, root / f"job-{work.id}.sqlite", cancelled)
            if not cancelled.is_set():
                self.store.complete(work, report, publish=bool(policy.publish and report.approved and report.pull_request))
        elif work.stage == "publish":
            self._publish(work, policy)

    def run_once(self) -> bool:
        work = self.store.claim()
        if work is None:
            return False
        done, cancelled = Event(), Event()

        def heartbeat() -> None:
            while not done.wait(LEASE_SECONDS / 4):
                try:
                    if self.store.renew(work):
                        continue
                except sqlite3.Error:
                    pass
                cancelled.set()
                return

        thread = Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            self._process(work, cancelled)
        except GitHubError as error:
            self.store.fail(work, str(error), retry=error.retryable, delay=error.delay)
        except (CheckpointError, OSError, sqlite3.Error):
            self.store.fail(work, "The local worker could not complete the saved work item.", retry=True)
        finally:
            done.set()
            thread.join(timeout=4)
        return True
