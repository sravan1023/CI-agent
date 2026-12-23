"""Normalization and internal parser records."""

import re
from dataclasses import dataclass, field

from ci_agent.models import Evidence, StackFrame
from ci_agent.redaction import REDACTED, clean
_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})[ \t]")
_EXCEPTION = re.compile(r"^(?P<type>(?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)(?::\s*(?P<message>.*))?$")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}", re.ASCII)
def log_line(value: str) -> str:
    return _TIMESTAMP.sub("", clean(value))


def log_lines(text: str):
    """Yield physical line positions and keep only names from Actions env blocks."""
    env_indent = None
    for number, raw in enumerate(text.split("\n"), 1):
        visible = log_line(raw)
        line = visible.strip()
        indent = len(visible) - len(visible.lstrip())
        variable, separator, _ = line.partition(":")
        if line == "env:":
            env_indent = indent
        elif line and env_indent is not None:
            if indent > env_indent and separator and _ENV_NAME.fullmatch(variable):
                yield number, "", variable
                continue
            env_indent = None
        yield number, line, None


def diagnostic(value: str | None, declared_type: str | None = None) -> tuple[str | None, str | None]:
    message = value.strip() if value else ""
    match = _EXCEPTION.fullmatch(message)
    if match:
        name = match["type"].rsplit(".", 1)[-1]
        if name.endswith(("Error", "Exception", "Exit", "Interrupt")) or name in {"Failed", "ExceptionGroup"}:
            return name, match["message"] or None
    return declared_type.rsplit(".", 1)[-1] if declared_type else None, message or None


def normalize_path(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def normalize_node(node: str) -> str:
    path, sep, selector = node.partition("::")
    return normalize_path(path) + sep + selector


def comparable_node(node: str) -> str:
    path, sep, selector = normalize_node(node).partition("::")
    path = re.sub(r"^(?:/home/runner/work/|[A-Za-z]:/a/)([^/]+)/\1/", "", path)
    return path + sep + selector


@dataclass
class Finding:
    evidence: list[Evidence]
    test_id: str | None = None
    case_name: str | None = None
    stage: str | None = None
    exception: str | None = None
    message: str | None = None
    assertion: Evidence | None = None
    frames: list[StackFrame] = field(default_factory=list)
    step: str | None = None
    step_index: int = 0
    session: int | None = None
    suite: str | None = None

    @property
    def identity_is_redacted(self) -> bool:
        return any(REDACTED in value for value in (self.test_id or "", self.case_name or "", self.message or ""))
