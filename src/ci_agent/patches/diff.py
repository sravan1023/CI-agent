"""Apply a bounded, single-file unified diff to immutable source bytes."""

import ast
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from ci_agent.redaction import clean
from ci_agent.sandbox.snapshot import safe_path

MAX_DIFF_BYTES = 24 * 1024
MAX_CHANGED_LINES = 50
_HEADER = re.compile(rb"@@ -(\d{1,6})(?:,(\d{1,6}))? \+(\d{1,6})(?:,(\d{1,6}))? @@(?: .*)?\Z")
_NO_NEWLINE = b"\\ No newline at end of file"
_SUPPRESSION = re.compile(
    rb"(?:\b(?:pytest|unittest)\s*\.\s*(?:mark\s*\.\s*)?(?:skip\w*|xfail|disable\w*)"
    rb"|#\s*(?:noqa\b|type:\s*ignore\b|pragma:\s*no\s*cover\b|pytest:|ruff:|mypy:|pyright:))", re.I,
)


class PatchPolicyError(ValueError):
    """A candidate is outside the allowed scope or cannot be applied exactly."""


@dataclass(frozen=True)
class AppliedPatch:
    content: bytes
    added: int
    removed: int


@dataclass(frozen=True)
class EditScope:
    lines: frozenset[int]
    after: frozenset[int]


def allowed_source(path: str) -> bool:
    if not safe_path(path):
        return False
    location = PurePosixPath(path)
    name = location.name.lower()
    return (
        name.endswith(".py") and name not in {"conftest.py", "setup.py", "noxfile.py", "test.py", "tests.py"}
        and not name.startswith((".", "test_", "pytest_")) and not name.endswith(("_test.py", "_tests.py"))
        and all(part.lower() not in {"test", "tests", "fixtures", "benchmarks"} and not part.startswith(".")
                for part in location.parts[:-1])
    )


def _hunk_body(rows: list[bytes], index: int) -> tuple[list[tuple[bytes, bytes]], int]:
    body = []
    while index < len(rows) and rows[index][:1] in (b" ", b"+", b"-"):
        prefix, content = rows[index][:1], rows[index][1:] + b"\n"
        index += 1
        if index < len(rows) and rows[index] == _NO_NEWLINE:
            content = content[:-1]
            index += 1
        body.append((prefix, content))
    return body, index


def apply_candidate(source: bytes, patch: bytes, path: str, scope: EditScope) -> AppliedPatch:
    """Check old lines and hunk offsets exactly, without invoking Git or the source."""
    if not allowed_source(path) or not (scope.lines or scope.after):
        raise PatchPolicyError("The affected location is outside the allowed source paths.")
    if not patch or len(patch) > MAX_DIFF_BYTES or not patch.endswith(b"\n"):
        raise PatchPolicyError("The diff must be a bounded UTF-8 unified diff with a final newline.")
    try:
        decoded = patch.decode("utf-8")
        source.decode("utf-8")
    except UnicodeDecodeError:
        raise PatchPolicyError("The source and diff must be UTF-8 text.") from None
    if (
        b"\0" in source or b"\0" in patch or "PRIVATE KEY-----" in decoded
        or b"\r" in source.replace(b"\r\n", b"") or b"\r" in patch.replace(b"\r\n", b"")
        or clean(decoded) != decoded.replace("\r", "")
    ):
        raise PatchPolicyError("The diff contains binary data, sensitive text, or unsupported control characters.")
    rows = patch[:-1].split(b"\n")
    relative = path.encode()
    if rows[0] == b"diff --git a/" + relative + b" b/" + relative:
        rows = rows[1:]
    if rows[:2] != [b"--- a/" + relative, b"+++ b/" + relative]:
        raise PatchPolicyError("The diff must modify exactly the confirmed source path.")

    # Git unifies by LF, so split only on that byte and retain exact CRLF and EOF behavior.
    original = source.split(b"\n")
    old_lines = [line + b"\n" for line in original[:-1]] + ([original[-1]] if original[-1] else [])
    output = []
    cursor = added = removed = 0
    index = 2
    previous_start = -1
    while index < len(rows):
        header = _HEADER.fullmatch(rows[index])
        if header is None:
            raise PatchPolicyError("Unsupported diff metadata, extra file, or malformed hunk.")
        old_line, old_size, new_line, new_size = (
            int(header[1]), int(header[2] or b"1"), int(header[3]), int(header[4] or b"1"),
        )
        start = old_line - 1 if old_size else old_line
        new_start = new_line - 1 if new_size else new_line
        if (
            start < cursor or start <= previous_start or start > len(old_lines)
            or len(output) + start - cursor != new_start
        ):
            raise PatchPolicyError("The diff coordinates do not match the committed source.")
        output.extend(old_lines[cursor:start])
        cursor, previous_start = start, start
        body, index = _hunk_body(rows, index + 1)
        if (
            not body or sum(mark != b"+" for mark, _ in body) != old_size
            or sum(mark != b"-" for mark, _ in body) != new_size
        ):
            raise PatchPolicyError("The hunk line counts do not match its body.")
        for mark, content in body:
            if mark != b"+":
                if cursor >= len(old_lines) or old_lines[cursor] != content:
                    raise PatchPolicyError("The diff does not apply exactly to the committed source.")
                cursor += 1
            if mark == b"-":
                if cursor not in scope.lines:
                    raise PatchPolicyError("The diff removes source outside the confirmed line range.")
                removed += 1
            if mark == b"+":
                if cursor not in scope.after:
                    raise PatchPolicyError("The diff adds source outside the confirmed line range.")
                if _SUPPRESSION.search(content):
                    raise PatchPolicyError("The diff adds a test suppression or validation override.")
                added += 1
            if mark != b"-":
                output.append(content)
            if added + removed > MAX_CHANGED_LINES:
                raise PatchPolicyError("The diff exceeds the 50 changed line limit.")
    output.extend(old_lines[cursor:])
    if any(not line.endswith(b"\n") for line in output[:-1]):
        raise PatchPolicyError("The diff places an end-of-file line before other source.")
    content = b"".join(output)
    if not (added + removed) or content == source or not content.strip():
        raise PatchPolicyError("The diff must produce a nonempty source change.")
    try:
        ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        raise PatchPolicyError("The patched file does not parse as Python.") from None
    return AppliedPatch(content, added, removed)
