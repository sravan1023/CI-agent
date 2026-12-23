"""Classify observable failure diagnostics."""

import re

from ci_agent.models import Category


def classify(stage: str | None, exception: str | None, message: str | None, test_id: str | None) -> Category:
    diagnostic = f"{exception or ''} {message or ''}"
    if re.search(r"\bModuleNotFoundError\b|No module named\b|No matching distribution found\b", diagnostic, re.I):
        return "dependency"
    if re.search(r"\b(?:configuration error|invalid configuration|missing environment variable)\b", diagnostic, re.I):
        return "configuration"
    if re.search(r"\b(?:runner lost|runner disconnected|no space left on device)\b", diagnostic, re.I):
        return "infrastructure"
    if stage == "collection":
        return "collection"
    if test_id or stage in {"setup", "call", "teardown"}:
        return "test"
    return "unknown"
