"""Rank likely fault locations using only saved evidence and Git context."""

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from ci_agent.localization.models import (
    ContextBundle, ContextItem, Contribution, EvidenceReference, FailureLocalization, Localization, Suspect,
)
from ci_agent.models import Evidence, FailureRecord
from ci_agent.repository.models import Change, Hunk, RepositoryContext

TOP_SUSPECTS = 3
MAX_FAILURES = 60
MAX_CONTEXT_ITEMS = 12
MAX_CONTEXT_CHARS = 6000
MAX_ITEM_CHARS = 1000

_POINTS = {
    "changed_line": 7,
    "relevant_configuration": 5,
    "stack_frame": 4,
    "import": 3,
    "called_symbol": 2,
    "changed_file": 2,
    "failing_test": 1,
}
_MANIFESTS = {
    "pyproject.toml", "setup.cfg", "Pipfile", "Pipfile.lock", "poetry.lock", "uv.lock", "pdm.lock",
    "requirements.txt", "requirements-dev.txt",
}
_MISSING_PACKAGE = re.compile(
    r"""No module named ['"]?([A-Za-z][\w.-]*)|No matching distribution found for ([A-Za-z][\w.-]*)""", re.I
)


@dataclass
class Candidate:
    reasons: dict[str, Contribution] = field(default_factory=dict)
    span: tuple[int, int] | None = None
    span_weight: int = 0

    def add(self, signal: str, reason: str, refs: list[str], span: tuple[int, int] | None = None) -> None:
        if signal in self.reasons:
            return
        points = _POINTS[signal]
        self.reasons[signal] = Contribution(signal=signal, points=points, reason=reason, evidence_ids=list(dict.fromkeys(refs)))
        if span is not None and points > self.span_weight:
            self.span, self.span_weight = span, points

    def record(self, path: str) -> Suspect:
        reasons = sorted(self.reasons.values(), key=lambda reason: (-reason.points, reason.signal))
        start, end = self.span or (None, None)
        return Suspect(
            path=path, score=sum(reason.points for reason in reasons), start_line=start, end_line=end, contributions=reasons,
        )


class References:
    def __init__(self, failure_id: str, context: RepositoryContext):
        self.failure_id = failure_id
        self.revision, self.base = context.revision.selected, context.comparison.base
        self.records = {}

    def _reference(
        self, source, location: str, path: str | None = None, start: int | None = None,
        end: int | None = None, comparison: bool = False,
    ) -> str:
        key = (source, location, path, start, end, comparison)
        if key not in self.records:
            identifier = f"{self.failure_id}-e{len(self.records) + 1}"
            self.records[key] = EvidenceReference(
                id=identifier, source=source, location=location, path=path, start_line=start, end_line=end,
                revision=self.revision if source == "git" else None, base=self.base if comparison else None,
            )
        return self.records[key].id

    def observed(self, evidence: Evidence) -> str:
        return self._reference(evidence.source, evidence.location)

    def file(self, path: str, start: int | None = None, end: int | None = None) -> str:
        location = f"{path}:{start}-{end or start}" if start is not None else path
        return self._reference("git", location, path, start, end or start)

    def change(self, path: str, hunk: Hunk | None = None) -> str:
        if hunk is None:
            return self._reference("git", f"Compared {path}", path, comparison=True)
        location = f"{path} @@ -{hunk.old_start},{hunk.old_count} +{hunk.new_start},{hunk.new_count} @@"
        start = hunk.new_start if hunk.new_count else None
        end = start + hunk.new_count - 1 if start is not None else None
        return self._reference("git", location, path, start, end, comparison=True)

    def used(self, identifiers: set[str]) -> list[EvidenceReference]:
        return [entry for entry in self.records.values() if entry.id in identifiers]


def added_lines(hunk: Hunk):
    line = hunk.new_start
    for row in hunk.lines:
        if row.startswith("+"):
            yield line
        if row.startswith((" ", "+")):
            line += 1


def _overlap(change: Change | None, low: int, high: int) -> tuple[Hunk, int] | None:
    if change is not None:
        for hunk in change.hunks:
            for line in added_lines(hunk):
                if low <= line <= high:
                    return hunk, line
    return None


def _observations(failure: FailureRecord) -> list[Evidence]:
    evidence = [failure.assertion] if failure.assertion else []
    for observation in failure.observations:
        evidence.extend(observation.evidence)
        evidence.extend(frame.evidence for frame in observation.frames)
    return evidence


def _category_path(failure: FailureRecord, path: str) -> bool:
    name = PurePosixPath(path).name
    manifest = name in _MANIFESTS or (name.startswith("requirements") and name.endswith(".txt"))
    workflow = path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))
    if failure.category == "dependency":
        return manifest
    if failure.category in {"configuration", "infrastructure"}:
        return workflow or name in {"pyproject.toml", "tox.ini", ".python-version"}
    return False


def _missing_package(failure: FailureRecord) -> str | None:
    if match := _MISSING_PACKAGE.search(failure.message or ""):
        module, package = match.groups()
        return re.sub(r"[-_.]+", "-", module.split(".")[0] if module else package).lower()
    return None


def _rank(failure: FailureRecord, context: RepositoryContext, refs: References) -> list[Suspect]:
    changes = {
        change.path: change for change in context.changes if change.issue in {None, "preview_limit"}
    }
    candidates: dict[str, Candidate] = {path: Candidate() for path in changes}
    observed = _observations(failure)
    by_location = {evidence.location: evidence for evidence in observed}

    for mapping in context.mappings:
        path, line = mapping.path, mapping.observed_line
        if mapping.failure_id != failure.id or not path or mapping.issue:
            continue
        candidate = candidates.setdefault(path, Candidate())
        evidence = by_location.get(mapping.evidence_location)
        reference = refs.observed(evidence) if evidence else refs.file(path, line)
        if mapping.kind == "frame" and line is not None:
            candidate.add("stack_frame", "The traceback points to this file.", [reference, refs.file(path, line)], (line, line))
            if hit := _overlap(changes.get(path), line, line):
                candidate.add("changed_line", "A changed line matches the traceback line.", [reference, refs.change(path, hit[0])], (line, line))
        elif mapping.kind in {"test", "collection"}:
            candidate.add("failing_test", "The failure evidence identifies this test file.", [reference])

    for link in context.python_links:
        if link.failure_id != failure.id:
            continue
        candidate = candidates.setdefault(link.target, Candidate())
        imported = refs.file(link.importer, link.import_line)
        candidate.add("import", "The failing test imports this module.", [imported, refs.file(link.target)])
        if link.call_line is not None and link.start_line is not None and link.end_line is not None:
            span = (link.start_line, link.end_line)
            called = [refs.file(link.importer, link.call_line), refs.file(link.target, *span)]
            candidate.add("called_symbol", f"The failing test calls {link.symbol} in this file.", called, span)
            if hit := _overlap(changes.get(link.target), *span):
                candidate.add(
                    "changed_line", f"The diff changes a line inside {link.symbol}.",
                    [*called, refs.change(link.target, hit[0])], span,
                )

    for path, change in changes.items():
        position = next((line for hunk in change.hunks for line in added_lines(hunk)), None)
        candidates[path].add(
            "changed_file", f"This file was {change.status.replace('_', ' ')} relative to the selected base.",
            [refs.change(path)], (position, position) if position is not None else None,
        )
    category_excerpts = {item.path: item for item in context.excerpts if _category_path(failure, item.path)}
    package = _missing_package(failure)
    if observed and failure.category in {"dependency", "configuration", "infrastructure"}:
        log_reference = refs.observed(observed[0])
        for path in sorted(set(category_excerpts) | {path for path in changes if _category_path(failure, path)}):
            excerpt = category_excerpts.get(path)
            text = excerpt.text if excerpt else ""
            words = set(re.sub(r"[-_.]+", "-", word).lower() for word in re.findall(r"[A-Za-z][\w.-]*", text))
            package_match = package is not None and package in words
            requirement = bool(re.search(r"(?<![\w/])" + re.escape(path) + r"(?![\w./-])", " ".join(
                observation.step or "" for observation in failure.observations
            )))
            if not (path in changes or package_match or requirement):
                continue
            candidate = candidates.setdefault(path, Candidate())
            if package_match:
                reason = f"This manifest mentions the package named in the dependency failure ({package})."
            elif requirement:
                reason = "The failed step refers to this configuration file."
            else:
                reason = f"This changed configuration is relevant to the {failure.category} failure."
            locator = refs.file(path, excerpt.start_line, excerpt.end_line) if excerpt else refs.change(path)
            candidate.add("relevant_configuration", reason, [log_reference, locator])

    ordered = sorted((item.record(path) for path, item in candidates.items()), key=lambda item: (-item.score, item.path))
    return ordered[:TOP_SUSPECTS]


def _bundle(failure: FailureRecord, context: RepositoryContext, suspects: list[Suspect], refs: References) -> ContextBundle:
    items: dict[str, ContextItem] = {}

    def add(identifier: str, kind, text: str):
        if text:
            items.setdefault(identifier, ContextItem(evidence_id=identifier, kind=kind, text=text))

    observed = _observations(failure)
    # Keep the failing assertion and summary before broader log excerpts.
    prioritized = sorted(observed, key=lambda value: (
        value is not failure.assertion, not value.excerpt.startswith(("FAILED ", "ERROR ")),
    ))
    for evidence in prioritized:
        add(refs.observed(evidence), "failure", evidence.excerpt)
    if context.revision.selected and context.revision.status not in {"conflict", "unavailable"}:
        scope = {mapping.path for mapping in context.mappings if mapping.failure_id == failure.id and not mapping.issue}
        scope.update(item.path for item in suspects)
        for kind in ("test", "requirement", "source", "manifest", "workflow"):
            for item in context.excerpts:
                if item.kind == kind and (kind == "requirement" or item.path in scope):
                    label = kind if kind in {"test", "requirement", "source"} else "configuration"
                    add(refs.file(item.path, item.start_line, item.end_line), label, item.text)
        changes = {change.path: change for change in context.changes}
        for suspect in suspects:
            if change := changes.get(suspect.path):
                matching = {
                    identifier for reason in suspect.contributions if reason.signal == "changed_line"
                    for identifier in reason.evidence_ids
                }
                ranked_hunks = sorted(change.hunks, key=lambda hunk: refs.change(change.path, hunk) not in matching)
                for hunk in ranked_hunks:
                    add(refs.change(change.path, hunk), "diff", "\n".join(hunk.lines))

    # Reserve space for repository evidence even when the traceback is long.
    values = list(items.values())
    ordered = [item for item in values if item.kind == "failure"][:2]
    for kind in ("test", "requirement", "source", "diff", "configuration"):
        if first := next((item for item in values if item.kind == kind), None):
            ordered.append(first)
    selected = {item.evidence_id for item in ordered}
    ordered.extend(item for item in values if item.kind != "failure" and item.evidence_id not in selected)
    ordered.extend(item for item in values if item.kind == "failure" and item.evidence_id not in selected)
    bundle = ContextBundle()
    remaining = MAX_CONTEXT_CHARS
    for item in ordered:
        if len(bundle.items) == MAX_CONTEXT_ITEMS or remaining == 0:
            break
        limit = min(remaining, MAX_ITEM_CHARS)
        if len(item.text) > limit:
            item = item.model_copy(update={"text": item.text[:limit]})
            bundle.truncated_items += 1
        bundle.items.append(item)
        remaining -= len(item.text)
    bundle.omitted_items = len(items) - len(bundle.items)
    return bundle


def localize(failures: list[FailureRecord], context: RepositoryContext) -> Localization:
    results = []
    for failure in failures[:MAX_FAILURES]:
        refs = References(failure.id, context)
        suspects = []
        notes = []
        if context.revision.status == "conflict":
            status = "revision_conflict"
            notes.append("The tested revision conflicts with the selected revision.")
        elif context.revision.selected is None or context.revision.status == "unavailable":
            status = "revision_unavailable"
            notes.append("No repository revision is available to rank.")
        else:
            suspects = _rank(failure, context, refs)
            status = "ranked" if suspects else "no_candidates"
            if not suspects:
                notes.append("No tracked files had usable evidence for this failure.")
        bundle = _bundle(failure, context, suspects, refs)
        used = {identifier for item in suspects for reason in item.contributions for identifier in reason.evidence_ids}
        used.update(item.evidence_id for item in bundle.items)
        results.append(FailureLocalization(
            failure_id=failure.id, status=status, suspects=suspects, evidence=refs.used(used), context=bundle, diagnostics=notes,
        ))
    return Localization(
        revision=context.revision.selected, comparison_base=context.comparison.base,
        exploratory=context.revision.status == "unbound", failures=results, omitted_failures=max(0, len(failures) - MAX_FAILURES),
    )
