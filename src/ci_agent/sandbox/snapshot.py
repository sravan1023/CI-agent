"""Construct a bounded archive directly from local Git objects."""

import io
import re
import tarfile
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from ci_agent.repository.git_objects import GitError, GitObjects
from ci_agent.sandbox.actions import HunkReference, TestInvocation

MAX_FILE_BYTES = 1024 * 1024
MAX_SEED_BYTES = 16 * 1024 * 1024
MAX_FILES = 2048
_PATH_PART = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_. -]{0,119}\Z", re.ASCII)
_TEST_PART = re.compile(r"(?:[A-Za-z_]\w*::)*test[A-Za-z0-9_]*(?:\[[A-Za-z0-9_./:+,=@ -]{1,250}\])?\Z", re.ASCII)
_CREDENTIAL_FILE = {".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials.json", "id_rsa", "id_ed25519"}
_KEY_MATERIAL = re.compile(
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|(?:gh[pousr]_[A-Za-z0-9_]{24,}|github_pat_[A-Za-z0-9_]{24,}|sk-(?:proj-)?[A-Za-z0-9_-]{24,})"
)


class SnapshotError(ValueError):
    """A selected commit, path, or hunk cannot be materialized."""


@dataclass(frozen=True)
class SourceReplacement:
    path: str
    base_blob: str
    content: bytes


def safe_path(path: str) -> bool:
    return bool(path) and len(path) <= 500 and all(
        part.lower() not in {".", "..", ".git"} and _PATH_PART.fullmatch(part)
        for part in path.split("/")
    )


def _excluded(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return name in _CREDENTIAL_FILE or name == ".env" or name.startswith(".env.") or name.endswith(
        (".pem", ".key", ".p12", ".pfx"),
    )


def selectors(action: TestInvocation) -> list[str]:
    selection = action.selection
    if selection.kind == "suite":
        return []
    if selection.kind == "file":
        values = [selection.path]
    elif selection.kind == "ordered":
        values = selection.node_ids
    else:
        values = [selection.node_id]
    for value in values:
        path, separator, node = value.partition("::")
        if (
            not safe_path(path) or not path.endswith(".py")
            or (selection.kind == "file" and separator)
            or (selection.kind != "file" and (not separator or not _TEST_PART.fullmatch(node)))
        ):
            raise SnapshotError("The saved action contains an unsupported test selector.")
    if len(values) != len(set(values)):
        raise SnapshotError("An ordered selection must contain distinct test nodes.")
    return values


def reverse_recorded_hunk(git: GitObjects, hunk: HunkReference, current: bytes) -> bytes:
    old_entry = git.tree(hunk.base).get(hunk.path)
    new_entry = git.tree(hunk.revision).get(hunk.path)
    if (
        old_entry is None or new_entry is None or not old_entry.is_file or not new_entry.is_file
        or old_entry.oid != hunk.old_blob or new_entry.oid != hunk.new_blob
    ):
        raise SnapshotError("The recorded hunk no longer matches its Git blobs.")
    previous = git.blob(old_entry, limit=MAX_FILE_BYTES)
    try:
        old = previous.decode("utf-8-sig").splitlines(keepends=True)
        new = current.decode("utf-8-sig").splitlines(keepends=True)
    except UnicodeDecodeError:
        raise SnapshotError("The captured hunk does not refer to UTF-8 source.") from None
    if len(old) > 2500 or len(new) > 2500:
        raise SnapshotError("The captured hunk exceeds the source comparison limit.")
    for group in SequenceMatcher(None, old, new).get_grouped_opcodes(3):
        _, left, _, right, _ = group[0]
        _, _, left_end, _, right_end = group[-1]
        bounds = (
            left + (left < left_end), left_end - left,
            right + (right < right_end), right_end - right,
        )
        if bounds == (hunk.old_start, hunk.old_count, hunk.new_start, hunk.new_count):
            result = "".join([*new[:right], *old[left:left_end], *new[right_end:]]).encode("utf-8")
            return (b"\xef\xbb\xbf" if current.startswith(b"\xef\xbb\xbf") else b"") + result
    raise SnapshotError("The recorded hunk coordinates do not match the source comparison.")


def seed_archive(
    repo: Path, action: TestInvocation, hunk: HunkReference | None, *,
    replacement: SourceReplacement | None = None, require_python: bool = False,
) -> tuple[bytes, int]:
    selected = {value.partition("::")[0] for value in selectors(action)}
    if (action.hunk_id is None) != (hunk is None) or (
        hunk is not None and (hunk.id != action.hunk_id or hunk.revision != action.revision)
    ):
        raise SnapshotError("The reversal is outside the selected commit or approved hunk.")
    if replacement and (hunk or not safe_path(replacement.path) or len(replacement.content) > MAX_FILE_BYTES):
        raise SnapshotError("The candidate source replacement is outside the snapshot policy.")
    required = selected | ({replacement.path} if replacement else set())
    if hunk:
        required.add(hunk.path)
    try:
        git = GitObjects(repo)
        tree = git.tree(action.revision)
        omitted = 0
        visited = set()
        size = 0
        deadline = time.monotonic() + 30
        archive_data = io.BytesIO()
        with tarfile.open(fileobj=archive_data, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for path, entry in sorted(tree.items()):
                if time.monotonic() >= deadline:
                    raise SnapshotError("Preparing the snapshot exceeded its time limit.")
                if not entry.is_file or not safe_path(path) or _excluded(path):
                    if require_python and (path.lower().endswith((".py", ".pyi")) or entry.mode == "160000"):
                        raise SnapshotError("A Python source file or submodule was unavailable for full-suite validation.")
                    omitted += 1
                    continue
                if len(visited) >= MAX_FILES:
                    raise SnapshotError("The selected Git tree exceeds the snapshot file limit.")
                data = git.blob(entry, limit=MAX_FILE_BYTES)
                if hunk is not None and path == hunk.path:
                    data = reverse_recorded_hunk(git, hunk, data)
                if replacement and path == replacement.path:
                    if entry.oid != replacement.base_blob:
                        raise SnapshotError("The candidate source replacement does not match the committed blob.")
                    data = replacement.content
                if _KEY_MATERIAL.search(data):
                    if require_python and path.lower().endswith((".py", ".pyi")):
                        raise SnapshotError("A Python source file was excluded from full-suite validation.")
                    omitted += 1
                    continue
                size += len(data)
                if size > MAX_SEED_BYTES:
                    raise SnapshotError("The selected Git tree exceeds the snapshot size limit.")
                info = tarfile.TarInfo(path)
                info.size, info.mode = len(data), 0o644
                archive.addfile(info, io.BytesIO(data))
                visited.add(path)
        if not required.issubset(visited):
            raise SnapshotError("A selected test or source path was unavailable in the prepared snapshot.")
        return archive_data.getvalue(), omitted
    except GitError:
        raise SnapshotError("A required local Git object is missing or exceeds the read limit.") from None
