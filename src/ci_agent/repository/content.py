"""Bounded source excerpts and diffs from committed text."""

import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import PurePosixPath

from ci_agent.parsers.common import clean
from ci_agent.repository.environment import is_workflow, manifest_facts, projected_workflow
from ci_agent.repository.git_objects import Entry, GitError, GitObjects, OutputLimit
from ci_agent.repository.models import Change, Declaration, Excerpt, Hunk

MAX_FILE_LINES = 2500
MAX_PREVIEW_LINE = 300
MAX_HUNK_ROWS = 160
_PEM_START = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]*PRIVATE KEY-----")


def display(value: str) -> str:
    return clean(value).replace("\n", r"\n").replace("\t", r"\t").encode("utf-8", "backslashreplace").decode("utf-8")


def _sensitive(path: str) -> bool:
    name = PurePosixPath(path).name.casefold()
    return (
        name == ".env" or name.startswith(".env.") or name in {".netrc", ".npmrc", ".pypirc"}
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
    )


@dataclass
class FileText:
    raw: list[str]
    visible: list[str]
    declarations: list[Declaration]
    issue: str | None = None


class Content:
    def __init__(self, git: GitObjects):
        self.git = git
        self.cache: dict[tuple[str, Entry], FileText] = {}

    def _read(self, path: str, entry: Entry) -> FileText:
        if not entry.is_file:
            return FileText([], [], [], "symlink" if entry.mode == "120000" else "unsupported_entry")
        if _sensitive(path):
            return FileText([], [], [], "sensitive_file")
        try:
            data = self.git.blob(entry)
        except OutputLimit:
            return FileText([], [], [], "oversized")
        except GitError:
            return FileText([], [], [], "object_unavailable")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return FileText([], [], [], "non_utf8_or_binary")
        if "\0" in text:
            return FileText([], [], [], "binary")
        lines = text.splitlines(keepends=True)
        if len(lines) > MAX_FILE_LINES:
            return FileText([], [], [], "oversized")
        if is_workflow(path):
            visible, facts, issue = projected_workflow(path, text)
            return FileText(lines, visible, facts, issue)

        visible = []
        in_private_key = False
        for line in lines:
            in_private_key |= bool(_PEM_START.search(line))
            visible.append("[REDACTED]" if in_private_key else display(line.rstrip("\r\n")))
            if _PEM_END.search(line):
                in_private_key = False
        return FileText(lines, visible, manifest_facts(path, text))

    def read(self, path: str, entry: Entry | None) -> FileText:
        if entry is None:
            return FileText([], [], [])
        key = (path, entry)
        if key not in self.cache:
            self.cache[key] = self._read(path, entry)
        return self.cache[key]


def excerpt(source: FileText, path: str, revision: str, kind: str, center: int | None) -> Excerpt | None:
    if not source.visible or source.issue:
        return None
    start = max(0, center - 5) if center is not None else 0
    stop = min(len(source.visible), center + 4 if center is not None else 32)
    if start >= stop:
        return None
    return Excerpt(
        path=display(path), revision=revision, kind=kind, start_line=start + 1, end_line=stop,
        text="\n".join(preview(line) for line in source.visible[start:stop]),
    )


def preview(line: str) -> str:
    return line if len(line) <= MAX_PREVIEW_LINE else line[:MAX_PREVIEW_LINE] + " [line shortened]"


def _range_start(start: int, end: int) -> int:
    return start + 1 if start < end else start


def _hunks(before: FileText, after: FileText) -> tuple[list[Hunk], bool]:
    changes = SequenceMatcher(None, before.raw, after.raw).get_grouped_opcodes(3)
    hunks = []
    remaining = MAX_HUNK_ROWS
    for group in changes:
        if remaining == 0:
            return hunks, True
        _, old_start, _, new_start, _ = group[0]
        _, _, old_end, _, new_end = group[-1]
        rows = []
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                rows.extend(" " + preview(line) for line in before.visible[a1:a2])
            if tag in {"replace", "delete"}:
                rows.extend("-" + preview(line) for line in before.visible[a1:a2])
            if tag in {"replace", "insert"}:
                rows.extend("+" + preview(line) for line in after.visible[b1:b2])
        hunks.append(Hunk(
            old_start=_range_start(old_start, old_end), old_count=old_end - old_start,
            new_start=_range_start(new_start, new_end), new_count=new_end - new_start, lines=rows[:remaining],
        ))
        if len(rows) > remaining:
            return hunks, True
        remaining -= len(rows)
    return hunks, False


def change_record(path: str, base: Entry | None, current: Entry | None, content: Content, include_hunks: bool) -> Change:
    if base is None:
        status = "added"
    elif current is None:
        status = "deleted"
    elif base.mode != current.mode and (not base.is_file or not current.is_file):
        status = "type_changed"
    else:
        status = "modified"
    change = Change(
        path=display(path), status=status, before_mode=base.mode if base else None,
        after_mode=current.mode if current else None,
        before_blob=base.oid if base and base.is_file else None,
        after_blob=current.oid if current and current.is_file else None,
    )
    if not include_hunks:
        change.issue = "preview_limit"
        return change
    before, after = content.read(path, base), content.read(path, current)
    if issue := before.issue or after.issue:
        change.issue = issue
        return change
    change.hunks, truncated = _hunks(before, after)
    if truncated:
        change.issue = "preview_limit"
    return change
