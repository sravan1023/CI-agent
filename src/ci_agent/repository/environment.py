"""Extract observed and declared runtime facts, with source locations."""

import re
import tomllib

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from ci_agent.parsers.common import log_lines
from ci_agent.repository.git_objects import OID
from ci_agent.repository.models import Declaration, Environment, RunFact

_PYTHON_VERSION = re.compile(r"\d{1,2}\.\d{1,2}(?:\.\d{1,3})?")
_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{0,127}", re.ASCII)
_PLATFORM = re.compile(r"platform (linux|win32|darwin|freebsd\d*) -- Python ([0-9.]+)(?:[,\s]|$)")
_CHECKOUT_SHA = re.compile(r"(?:##)?\[command\].*\bgit(?:\.exe)?\"? log -1 --format=%H\Z", re.I)
_FRIENDLY_REVISION_FIELDS = {
    "Tested commit": "tested_revision",
    "PR base SHA": "pr_base",
}


def observe_run(text: str) -> tuple[list[RunFact], bool]:
    facts: dict[tuple[str, str], RunFact] = {}
    counts: dict[str, int] = {}
    limited = False

    def add(kind, value: str, line: int) -> None:
        nonlocal limited
        if (kind, value) in facts:
            return
        count = counts.get(kind, 0)
        if count == (128 if kind == "variable" else 4):
            limited = True
            return
        facts[kind, value] = RunFact(kind=kind, value=value, line=line)
        counts[kind] = count + 1

    checkout_command = False
    for number, line, variable in log_lines(text):
        if checkout_command and OID.fullmatch(line):
            add("tested_revision", line.lower(), number)
        checkout_command = bool(_CHECKOUT_SHA.fullmatch(line))
        if variable:
            add("variable", variable, number)
            continue
        label, _, value = line.partition(": ")
        if label in _FRIENDLY_REVISION_FIELDS and OID.fullmatch(value):
            add(_FRIENDLY_REVISION_FIELDS[label], value.lower(), number)
        elif match := _PLATFORM.match(line):
            if _PYTHON_VERSION.fullmatch(match[2]):
                add("python", match[2], number)
                add("platform", match[1], number)
        elif label == "Python version" and _PYTHON_VERSION.fullmatch(value):
            add("python", value, number)

    return list(facts.values()), limited


def is_workflow(path: str) -> bool:
    return (
        path.startswith(".github/workflows/") and path.count("/") == 2
        and path.lower().endswith((".yaml", ".yml"))
    )


def _mapping(node) -> dict[str, Node]:
    if not isinstance(node, MappingNode):
        return {}
    return {key.value: value for key, value in node.value if isinstance(key, ScalarNode)}


def _variables(node, path: str, scope: str | None) -> list[Declaration]:
    if not isinstance(node, MappingNode):
        return []
    return [
        Declaration(kind="variable", value=key.value, path=path, line=key.start_mark.line + 1, scope=scope)
        for key, _ in node.value if isinstance(key, ScalarNode) and _NAME.fullmatch(key.value)
    ]


def workflow_facts(path: str, text: str) -> tuple[list[Declaration], str | None]:
    try:
        root = _mapping(yaml.compose(text, Loader=yaml.BaseLoader))
    except (yaml.YAMLError, RecursionError):
        return [], "invalid_workflow"
    result = _variables(root.get("env"), path, None)
    jobs = _mapping(root.get("jobs"))
    if len(jobs) > 64 or len(result) > 128:
        return [], "workflow_limit"
    for identifier, job_node in jobs.items():
        job = _mapping(job_node)
        if not _NAME.fullmatch(identifier.replace("-", "_")):
            continue
        result.extend(_variables(job.get("env"), path, identifier))
        runner = job.get("runs-on")
        if isinstance(runner, ScalarNode) and re.fullmatch(r"(?:ubuntu|windows|macos)-[a-z0-9.-]+", runner.value):
            result.append(Declaration(
                kind="runner", value=runner.value, path=path, line=runner.start_mark.line + 1, scope=identifier,
            ))
        steps = job.get("steps")
        if len(result) > 128:
            return [], "workflow_limit"
        if not isinstance(steps, SequenceNode):
            continue
        if len(steps.value) > 64:
            return [], "workflow_limit"
        for step_number, step_node in enumerate(steps.value, 1):
            step = _mapping(step_node)
            scope = f"{identifier}/step-{step_number}"
            result.extend(_variables(step.get("env"), path, scope))
            if len(result) > 128:
                return [], "workflow_limit"
            uses = step.get("uses")
            if not isinstance(uses, ScalarNode) or not uses.value.startswith("actions/setup-python@"):
                continue
            version = _mapping(step.get("with")).get("python-version")
            if isinstance(version, ScalarNode) and _PYTHON_VERSION.fullmatch(version.value):
                result.append(Declaration(
                    kind="python", value=version.value, path=path, line=version.start_mark.line + 1, scope=identifier,
                ))
    return result, None


def manifest_facts(path: str, text: str) -> list[Declaration]:
    if path == ".python-version":
        return [
            Declaration(kind="python", value=line.strip(), path=path, line=number)
            for number, line in enumerate(text.splitlines(), 1) if _PYTHON_VERSION.fullmatch(line.strip())
        ]
    if path != "pyproject.toml":
        return []
    try:
        value = tomllib.loads(text).get("project", {}).get("requires-python")
    except (tomllib.TOMLDecodeError, AttributeError, RecursionError):
        return []
    if not isinstance(value, str) or not re.fullmatch(r"[0-9.*<>=!,~ +\-]+", value):
        return []
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"^\s*requires-python\s*=", line):
            return [Declaration(kind="python_constraint", value=value, path=path, line=number)]
    return []


def compare_environment(facts: list[RunFact], declarations: list[Declaration], job: str | None) -> Environment:
    runtime = [fact for fact in facts if fact.kind in {"python", "platform", "variable"}]
    observed = {fact.value for fact in runtime if fact.kind == "python"}
    workflow_python = {
        (entry.path, entry.value) for entry in declarations if entry.kind == "python" and job is not None
        and entry.scope == job and is_workflow(entry.path)
    }
    differences = []
    if len(observed) == len(workflow_python) == 1:
        actual, = observed
        (_, expected), = workflow_python
        actual_parts, expected_parts = actual.split("."), expected.split(".")
        if len(actual_parts) >= len(expected_parts) and actual_parts[:len(expected_parts)] != expected_parts:
            differences.append(f"Observed Python {actual} differs from the workflow's Python {expected}.")
    missing = []
    if not observed:
        missing.append("observed_python")
    if not workflow_python:
        missing.append("python_for_observed_job")
    if not any(fact.kind == "platform" for fact in runtime):
        missing.append("observed_platform")
    return Environment(observed=runtime, declared=declarations, differences=differences, missing=missing)


def projected_workflow(path: str, text: str) -> tuple[list[str], list[Declaration], str | None]:
    """Keep line positions while exposing only recognized configuration facts."""
    facts, issue = workflow_facts(path, text)
    visible = ["[configuration omitted]"] * len(text.splitlines())
    for fact in facts:
        field = {
            "python": "python-version", "runner": "runs-on", "variable": "env name",
        }[fact.kind]
        position = fact.line - 1
        if visible[position] == "[configuration omitted]":
            visible[position] = f"{field}: {fact.value}"
        else:
            visible[position] += f"; {field}: {fact.value}"
    return visible, facts, issue
