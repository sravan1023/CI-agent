"""Suppress common credentials and terminal control sequences in saved evidence."""

import re

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]")
_CREDENTIALS = re.compile(
    r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b(?:ghs_[A-Za-z0-9_.-]{12,}|gh[pour]_[A-Za-z0-9_]{12,}|github_pat_[A-Za-z0-9_]{12,}|AKIA[A-Z0-9]{16}|sk-[A-Za-z0-9_-]{16,})\b"
)
_ASSIGNMENT = re.compile(
    r"""(?i)(\b[\w.-]*(?:token|password|passwd|secret|api[_-]?key|credential)[\w.-]*["']?\s*[:=]\s*)"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;]+)"""
)
_URL_AUTH = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)", re.S)
REDACTED = "[REDACTED]"


def clean(value: str) -> str:
    value = _PEM.sub(lambda match: REDACTED + "\n" * match[0].count("\n"), value)
    value = _CONTROL.sub("", _ANSI.sub("", value))
    value = _CREDENTIALS.sub(REDACTED, value)
    value = _URL_AUTH.sub(r"\1[REDACTED]@", value)
    return _ASSIGNMENT.sub(r"\1[REDACTED]", value)
