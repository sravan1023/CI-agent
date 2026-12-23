"""Build a Git snapshot and connect it to the failure evidence."""

import re
from collections import defaultdict
from pathlib import Path, PurePosixPath

from ci_agent.models import FailureRecord
from ci_agent.parsers.common import REDACTED, comparable_node, normalize_path
from ci_agent.repository.content import Content, change_record, display, excerpt
from ci_agent.repository.environment import compare_environment, is_workflow, observe_run
from ci_agent.repository.git_objects import Entry, GitError, GitObjects
from ci_agent.repository.models import PathMapping, RepositoryContext, RunFact
from ci_agent.repository.python_links import inspect_python_links

MAX_MAPPINGS = 60
MAX_CHANGED_PATHS = 100
MAX_DIFF_PREVIEWS = 24
MAX_EXCERPTS = 24
MAX_CONFIG_FILES = 24
_MANIFESTS = {
    "pyproject.toml", "requirements.txt", "requirements-dev.txt", "setup.cfg", "Pipfile",
    "Pipfile.lock", "poetry.lock", "uv.lock", "pdm.lock", ".python-version", "tox.ini",
}
_REQUIREMENTS = ("README.md", "README.rst", "REQUIREMENTS.md", "SPEC.md", "docs/requirements.md")
_COMMON_WORDS = {"test", "tests", "python", "readme", "exact", "example", "module"}


class TreePaths:
    def __init__(self, tree: dict[str, Entry]):
        self.tree = tree
        self.by_name: dict[str, list[str]] = defaultdict(list)
        for path in tree:
            self.by_name[path.rsplit("/", 1)[-1].casefold()].append(path)

    def _crosses_git_link(self, path: str) -> bool:
        parts = path.split("/")
        return any(
            (entry := self.tree.get("/".join(parts[:length]))) is not None and not entry.is_file
            for length in range(1, len(parts))
        )

    def match(self, observed: str) -> tuple[str | None, str | None, str | None]:
        path = normalize_path(observed)
        if REDACTED in path or any(part in {"..", ".git"} for part in path.lower().split("/")):
            return None, None, "unsafe_path"
        relative = comparable_node(path)
        if self._crosses_git_link(relative):
            return None, None, "unsafe_path"
        if relative in self.tree:
            return relative, "exact", None
        windows = bool(re.match(r"^[A-Za-z]:/", path)) or path.startswith("//")
        absolute = windows or path.startswith("/")
        if not absolute and "/" in path:
            return None, None, "not_tracked"
        parts = [part for part in path.split("/") if part]
        if not parts:
            return None, None, "not_tracked"
        if windows:
            parts = [part.casefold() for part in parts]
        candidates = self.by_name.get(parts[-1].casefold(), [])
        for length in range(len(parts), 1 if absolute else 0, -1):
            suffix = "/".join(parts[-length:])
            if self._crosses_git_link(suffix):
                return None, None, "unsafe_path"
            matched = []
            for candidate in candidates:
                compared = candidate.casefold() if windows else candidate
                if compared == suffix or compared.endswith("/" + suffix):
                    matched.append(candidate)
            if len(matched) > 1:
                return None, None, "ambiguous"
            if matched:
                return matched[0], "suffix", None
        return None, None, "not_tracked"


def _bind_revisions(
    context: RepositoryContext, git: GitObjects, revision: str | None, base: str | None,
) -> bool:
    binding = context.revision
    observed = {fact.value for fact in binding.observed}
    if revision is None and len(observed) > 1:
        binding.status = "conflict"
        context.diagnostics.append("The log contains conflicting tested revisions. Select a revision explicitly to inspect it.")
        return False
    binding.selection = "explicit" if revision is not None else "log" if observed else "head"
    selected = revision if revision is not None else next(iter(observed), "HEAD")
    try:
        binding.selected = git.resolve(selected)
    except GitError:
        context.diagnostics.append({
            "explicit": "The requested revision is unavailable in the local repository.",
            "log": "The tested revision from the log is unavailable in the local repository.",
            "head": "The local repository has no readable HEAD commit.",
        }[binding.selection])
        return False
    if observed and observed != {binding.selected}:
        binding.status = "conflict"
        context.diagnostics.append("The selected revision conflicts with tested revision evidence in the log.")
    elif observed:
        binding.status = "matched"
    elif revision is not None:
        binding.status = "explicit"
    else:
        binding.status = "unbound"
        context.diagnostics.append("Local HEAD is an exploratory snapshot. The log did not identify the tested revision.")

    comparison = context.comparison
    try:
        comparison.parents = git.parents(binding.selected)
    except GitError:
        context.diagnostics.append("Could not read the selected commit's parent IDs.")
    if base is not None:
        target, comparison.selection = base, "explicit"
    elif comparison.pr_base:
        target, comparison.selection = comparison.pr_base, "pr_base"
    elif comparison.parents:
        target, comparison.selection = comparison.parents[0], "first_parent"
    else:
        context.diagnostics.append("No parent or comparison base is available for the selected commit.")
        return True
    try:
        comparison.base = git.resolve(target)
    except GitError:
        context.diagnostics.append({
            "explicit": "The requested comparison base is unavailable in local history.",
            "pr_base": "The pull request base is unavailable in local history.",
            "first_parent": "The selected commit's first parent is missing from local history.",
        }[comparison.selection])
    return True


def _failure_paths(failures: list[FailureRecord]):
    for failure in failures:
        path = failure.test_id.partition("::")[0] if failure.test_id else None
        collection = failure.stage == "collection" and failure.case_name and failure.case_name.endswith(".py")
        if path or collection:
            summary = next((
                evidence for observation in failure.observations for evidence in observation.evidence
                if evidence.excerpt.startswith(("FAILED ", "ERROR "))
            ), failure.assertion)
            yield failure.id, "test" if path else "collection", path or failure.case_name, None, (
                summary.location if summary else None
            )
        for observation in failure.observations:
            for frame in observation.frames:
                yield failure.id, "frame", frame.path, frame.line, frame.evidence.location


def _add_excerpt(context: RepositoryContext, candidate) -> None:
    if candidate is None or candidate in context.excerpts:
        return
    if len(context.excerpts) < MAX_EXCERPTS:
        context.excerpts.append(candidate)
    elif "Source excerpts reached the display limit." not in context.diagnostics:
        context.diagnostics.append("Source excerpts reached the display limit.")


def _map_failures(
    context: RepositoryContext, failures: list[FailureRecord], tree: dict[str, Entry], content: Content,
) -> set[str]:
    paths = TreePaths(tree)
    resolved = set()
    seen = set()
    for identifier, kind, observed, line, location in _failure_paths(failures):
        identity = (identifier, kind, observed, line, location)
        if identity in seen:
            continue
        if len(seen) == MAX_MAPPINGS:
            context.diagnostics.append("Failure path mappings reached the display limit.")
            break
        seen.add(identity)
        path, method, issue = paths.match(observed)
        if path is not None:
            resolved.add(path)
            source = content.read(path, tree[path])
            issue = source.issue
            if line is not None and not issue and not 1 <= line <= len(source.visible):
                issue = "line_out_of_range"
            if not issue:
                _add_excerpt(context, excerpt(
                    source, path, context.revision.selected, "test" if kind in {"test", "collection"} else "source", line,
                ))
        context.mappings.append(PathMapping(
            failure_id=identifier, kind=kind, observed_path=display(observed), observed_line=line,
            evidence_location=location, path=display(path) if path else None, match=method, issue=issue,
        ))
    return resolved


def _compare_tree(
    context: RepositoryContext, git: GitObjects, tree: dict[str, Entry], content: Content, mapped: set[str],
) -> list[str]:
    if context.comparison.base is None:
        return []
    try:
        base = git.tree(context.comparison.base)
    except GitError:
        context.diagnostics.append("Could not read the comparison base's tracked files within the input limit.")
        return []
    changed = sorted(path for path in tree.keys() | base.keys() if tree.get(path) != base.get(path))
    ordered = [*sorted(mapped.intersection(changed)), *(path for path in changed if path not in mapped)]
    if len(ordered) > MAX_CHANGED_PATHS:
        context.diagnostics.append(f"Showing {MAX_CHANGED_PATHS} of {len(ordered)} changed paths.")
    for index, path in enumerate(ordered[:MAX_CHANGED_PATHS]):
        change = change_record(path, base.get(path), tree.get(path), content, index < MAX_DIFF_PREVIEWS)
        context.changes.append(change)
        if change.hunks and path.endswith(".py") and path in tree and path not in mapped:
            hunk = change.hunks[0]
            source = content.read(path, tree[path])
            _add_excerpt(context, excerpt(source, path, context.revision.selected, "source", max(1, hunk.new_start)))
    return ordered[:MAX_CHANGED_PATHS]


def _configuration(
    context: RepositoryContext, tree: dict[str, Entry], content: Content, facts: list[RunFact], job: str | None,
) -> None:
    paths = [path for path in sorted(tree) if path in _MANIFESTS or is_workflow(path)]
    if len(paths) > MAX_CONFIG_FILES:
        context.diagnostics.append("Configuration files reached the inspection limit.")
    declarations = []
    for path in paths[:MAX_CONFIG_FILES]:
        source = content.read(path, tree[path])
        if source.issue:
            context.diagnostics.append(f"Configuration omitted for {display(path)} ({source.issue}).")
            continue
        declarations.extend(source.declarations)
        if is_workflow(path):
            lines = sorted({fact.line for fact in source.declarations})
            for line in lines[:6]:
                _add_excerpt(context, excerpt(source, path, context.revision.selected, "workflow", line))
        else:
            _add_excerpt(context, excerpt(source, path, context.revision.selected, "manifest", None))
    context.environment = compare_environment(facts, declarations, job)


def _requirement(context: RepositoryContext, tree: dict[str, Entry], content: Content, relevant_paths: set[str]) -> None:
    terms = {
        term for path in relevant_paths for term in re.findall(r"[A-Za-z]{4,}", PurePosixPath(path).stem.lower())
        if term not in _COMMON_WORDS
    }
    if not terms:
        return
    for path in _REQUIREMENTS:
        if path not in tree:
            continue
        source = content.read(path, tree[path])
        for number, line in enumerate(source.visible, 1):
            if not line.lstrip().startswith("#") and terms.intersection(re.findall(r"[a-z]{4,}", line.lower())):
                _add_excerpt(context, excerpt(source, path, context.revision.selected, "requirement", number))
                return


def repository_context(
    directory: Path, failures: list[FailureRecord], log: str, job: str | None,
    revision: str | None = None, base: str | None = None,
) -> RepositoryContext:
    facts, limited = observe_run(log)
    context = RepositoryContext(environment=compare_environment(facts, [], job))
    if limited:
        context.diagnostics.append("Some run metadata was omitted at the evidence limit.")
    context.revision.observed = [fact for fact in facts if fact.kind == "tested_revision"]
    context.comparison.pr_base_evidence = [fact for fact in facts if fact.kind == "pr_base"]
    bases = {fact.value for fact in context.comparison.pr_base_evidence}
    if len(bases) == 1:
        context.comparison.pr_base = next(iter(bases))
    elif len(bases) > 1:
        context.diagnostics.append("The log contains conflicting pull request base IDs.")
    try:
        git = GitObjects(directory)
    except (GitError, OSError) as error:
        context.diagnostics.append(str(error) if isinstance(error, GitError) else "Could not access the repository directory.")
        return context
    if not _bind_revisions(context, git, revision, base):
        return context
    try:
        tree = git.tree(context.revision.selected)
    except GitError:
        context.diagnostics.append("Could not read the selected commit's tracked files within the input limit.")
        return context
    content = Content(git)
    mapped = _map_failures(context, failures, tree, content)
    changed = _compare_tree(context, git, tree, content, mapped)
    _requirement(context, tree, content, mapped | set(changed))
    _configuration(context, tree, content, facts, job)
    if context.revision.status != "conflict":
        links, excerpts, limited = inspect_python_links(failures, context, tree, content)
        context.python_links = links
        for item in excerpts:
            _add_excerpt(context, item)
        if limited:
            context.diagnostics.append("Static Python inspection reached its limit.")
    return context
