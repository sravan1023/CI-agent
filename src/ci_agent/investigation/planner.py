"""Compile a dry-run experiment plan against the captured Git snapshot."""

import hashlib
import json
import re
from dataclasses import dataclass

from pydantic import BaseModel

from ci_agent.investigation.models import Hypothesis
from ci_agent.investigation.plan_models import (
    CompareRevision, ComparisonPlan, ExperimentBudgets, ExperimentPlan, ExperimentProposal, ProposalSet, ReverseHunk,
)
from ci_agent.localization.ranking import added_lines
from ci_agent.models import Analysis, FailureRecord
from ci_agent.repository.content import Content
from ci_agent.repository.git_objects import GitError, GitObjects
from ci_agent.repository.python_links import PythonSources, find_test_function
from ci_agent.sandbox.actions import (
    DEFAULT_PROFILE, FileSelection, HunkReference, OrderedSelection, RunnerProfile, SuiteSelection, TestInvocation,
    TestSelection,
)

_TEST_PATH = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.py\Z")
_TEST_NAME = re.compile(r"(?:[A-Za-z_]\w*::)*test[A-Za-z0-9_]*(?:\[[A-Za-z0-9_./:+,=@ -]{1,250}\])?\Z", re.ASCII)
_REGULAR = {"100644", "100755"}


class PlanError(ValueError):
    """Planning requires different or more complete evidence."""


def stable_id(prefix: str, item: BaseModel | dict) -> str:
    value = item.model_dump(mode="json") if isinstance(item, BaseModel) else item
    payload = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return f"{prefix}-{hashlib.sha256(payload).hexdigest()[:24]}"


def _hunk_references(analysis: Analysis) -> list[HunkReference]:
    repository = analysis.repository
    if repository is None or not repository.comparison.base or not repository.revision.selected:
        return []
    references = []
    for change in repository.changes:
        if (
            change.issue or change.status != "modified" or change.before_mode not in _REGULAR
            or change.after_mode not in _REGULAR or not change.before_blob or not change.after_blob
            or len(change.path) > 600 or not _TEST_PATH.fullmatch(change.path)
        ):
            continue
        for hunk in change.hunks:
            if any("[REDACTED]" in line or "[line shortened]" in line for line in hunk.lines):
                continue
            if sum(line.startswith(("-", " ")) for line in hunk.lines) != hunk.old_count:
                continue
            if sum(line.startswith(("+", " ")) for line in hunk.lines) != hunk.new_count:
                continue
            origin = dict(
                base=repository.comparison.base, revision=repository.revision.selected, path=change.path,
                old_blob=change.before_blob, new_blob=change.after_blob, old_start=hunk.old_start,
                old_count=hunk.old_count, new_start=hunk.new_start, new_count=hunk.new_count,
            )
            references.append(HunkReference(id=stable_id("hunk", origin), **origin))
    return references


class Snapshot:
    """Inspect only Git objects already named by the captured repository."""

    def __init__(self, analysis: Analysis):
        repository = analysis.repository
        if (
            repository is None or repository.revision.status not in {"explicit", "matched"}
            or repository.revision.selected is None or analysis._repo_path is None
        ):
            raise PlanError("A captured repository and consistent tested revision are required.")
        self.revision = repository.revision.selected
        self.parent = repository.comparison.parents[0] if repository.comparison.parents else None
        self.revisions = {value for value in (self.revision, self.parent, repository.comparison.base) if value}
        self.git = GitObjects(analysis._repo_path)
        self.content = Content(self.git)
        self.sources: dict[str, PythonSources] = {}
        self._source(self.revision)

    def _source(self, revision: str) -> PythonSources:
        if revision not in self.revisions:
            raise PlanError("The proposed revision is outside the captured comparison.")
        if revision not in self.sources:
            try:
                tree = self.git.tree(revision)
            except GitError:
                raise PlanError("A captured comparison revision is unavailable locally.") from None
            self.sources[revision] = PythonSources(tree, self.content)
        return self.sources[revision]

    def verify_test(self, revision: str, node_id: str, *, observed: bool) -> None:
        path, _, selector = node_id.partition("::")
        if len(node_id) > 600 or not _TEST_PATH.fullmatch(path) or not _TEST_NAME.fullmatch(selector):
            raise PlanError("The proposed test selector is unsupported.")
        sources = self._source(revision)
        entry = sources.tree.get(path)
        if entry is None or not entry.is_file:
            raise PlanError("The proposed test file is unavailable at that revision.")
        if "[" in selector:
            baseline = self._source(self.revision).tree.get(path)
            if not observed or baseline != entry:
                raise PlanError("A parameterized selector requires an observed test and an unchanged test blob.")
        module = sources.module(path)
        if module is None or find_test_function(module, selector) is None:
            raise PlanError("The selected test definition could not be verified in the committed file.")

    def verify_hunk(self, hunk: HunkReference) -> None:
        before = self._source(hunk.base).tree.get(hunk.path)
        after = self._source(hunk.revision).tree.get(hunk.path)
        if before is None or after is None or before.oid != hunk.old_blob or after.oid != hunk.new_blob:
            raise PlanError("The hunk's tracked files do not match its captured Git objects.")


@dataclass(frozen=True)
class Trial:
    role: str
    revision: str
    profile: str
    selection: TestSelection | FileSelection | SuiteSelection | OrderedSelection
    expected: str = "observe"
    hunk: str | None = None
    occurrence: int | str = 1


class Planner:
    def __init__(self, analysis: Analysis, limits: ExperimentBudgets, profiles: list[RunnerProfile], profile_id: str):
        self.analysis = analysis
        self.limits = limits
        self.profiles = {profile.id: profile for profile in profiles}
        if len(self.profiles) != len(profiles) or profile_id not in self.profiles:
            raise PlanError("Runner profiles must have distinct IDs and include the selected profile.")
        self.profile = self.profiles[profile_id]
        self.actions: dict[str, TestInvocation] = {}
        self.comparisons: list[ComparisonPlan] = []
        self.diagnostics: list[str] = []
        self.hunks = {hunk.id: hunk for hunk in _hunk_references(analysis)}
        self.snapshot = Snapshot(analysis)

    def observed_test(self, failure: FailureRecord) -> TestSelection:
        _, _, selector = (failure.test_id or "").partition("::")
        path = next((
            mapping.path for mapping in self.analysis.repository.mappings
            if mapping.failure_id == failure.id and mapping.kind == "test" and mapping.path and not mapping.issue
        ), None)
        if path is None or not selector:
            raise PlanError("The failure has no verified pytest test selector.")
        node_id = f"{path}::{selector}"
        self.snapshot.verify_test(self.snapshot.revision, node_id, observed=True)
        return TestSelection(node_id=node_id)

    def choose_hunk(self, hypothesis: Hypothesis) -> HunkReference | None:
        location = hypothesis.location
        if location is None or location.start_line is None:
            return None
        end = location.end_line or location.start_line
        recorded = {
            (change.path, hunk.old_start, hunk.new_start): hunk for change in self.analysis.repository.changes
            for hunk in change.hunks
        }
        matches = [
            hunk for hunk in self.hunks.values() if hunk.path == location.path and (
                any(location.start_line <= line <= end for line in added_lines(
                    recorded[hunk.path, hunk.old_start, hunk.new_start]
                ))
                or (not hunk.new_count and location.start_line <= max(1, hunk.new_start) <= end)
            )
        ]
        return matches[0] if len(matches) == 1 else None

    def _action(self, failure: FailureRecord, trial: Trial) -> TestInvocation:
        item = dict(
            role=trial.role, revision=trial.revision, profile_id=trial.profile, selection=trial.selection.model_dump(),
            expected=trial.expected, hunk_id=trial.hunk,
        )
        identifier = stable_id("action", {
            **item, "failure_id": failure.id, "signature": failure.signature, "occurrence": trial.occurrence,
        })
        return TestInvocation(
            id=identifier, ordinal=1, timeout_seconds=min(120, self.limits.diagnosis.elapsed_seconds), **item,
        )

    def _commit_group(
        self, failure: FailureRecord, hypotheses: list[Hypothesis], trials: list[Trial],
        comparisons: list[tuple[str, int, int, str]],
    ) -> bool:
        actions = [self._action(failure, trial) for trial in trials]
        additions = {action.id: action for action in actions if action.id not in self.actions}
        if len(self.actions) + len(additions) > self.limits.diagnosis.invocations:
            return False
        for action in additions.values():
            self.actions[action.id] = action.model_copy(update={"ordinal": len(self.actions) + 1})
        for factor, control, trial, falsifier in comparisons:
            restored = next((action.id for action in actions if action.role == "restored_baseline"), None)
            item = ComparisonPlan(
                failure_id=failure.id, expected_failure_signature=failure.signature,
                hypothesis_ids=[hypothesis.id for hypothesis in hypotheses],
                predictions={hypothesis.id: hypothesis.prediction for hypothesis in hypotheses},
                factor=factor, control_id=actions[control].id, trial_id=actions[trial].id,
                restored_control_id=restored if factor == "hunk" else None, falsifier=falsifier,
            )
            if item not in self.comparisons:
                self.comparisons.append(item)
        return True

    def automatic(self, failure: FailureRecord, hypotheses: list[Hypothesis], test: TestSelection) -> None:
        chosen = hypotheses[0]
        hunk = self.choose_hunk(chosen)
        parent = self.snapshot.parent
        if parent:
            try:
                self.snapshot.verify_test(parent, test.node_id, observed=True)
            except PlanError as error:
                self.diagnostics.append(f"{failure.id}: Parent control omitted. {error}")
                parent = None
        if hunk:
            try:
                self.snapshot.verify_hunk(hunk)
            except PlanError as error:
                self.diagnostics.append(f"{failure.id}: Reversal omitted. {error}")
                hunk = None
        if hunk:
            if self._reversal(failure, hypotheses, test, hunk, parent):
                return
            if parent and self._reversal(failure, hypotheses, test, hunk, None):
                self.diagnostics.append(f"{failure.id}: Parent control omitted to reserve the restored baseline.")
                return
            self.diagnostics.append(f"{failure.id}: The reversal and its controls exceed the remaining runner budget.")
            return
        if parent:
            self.propose(failure, chosen, test, CompareRevision(kind="compare_revision", hypothesis_id=chosen.id, revision=parent))
        else:
            self.propose(failure, chosen, test, None)
            self.diagnostics.append(f"{failure.id}: Only a baseline is available. No isolated change or parent control was verified.")

    def _baseline(self, test: TestSelection, *, expected: str = "original_failure") -> Trial:
        return Trial("baseline", self.snapshot.revision, self.profile.id, test, expected)

    def _reversal(
        self, failure: FailureRecord, hypotheses: list[Hypothesis], test: TestSelection,
        hunk: HunkReference, parent: str | None = None,
    ) -> bool:
        trials = [self._baseline(test)]
        comparisons = []
        if parent:
            trials.append(Trial("revision_control", parent, self.profile.id, test))
            comparisons.append(("revision", 0, 1, "The original failure also occurs on the comparison revision."))
        trials.append(Trial("hunk_reversal", self.snapshot.revision, self.profile.id, test, "pass_if_supported", hunk.id))
        comparisons.append(("hunk", 0, len(trials) - 1, "The same failure signature persists after reversing the one captured hunk."))
        trials.append(Trial(
            "restored_baseline", self.snapshot.revision, self.profile.id, test, "original_failure_if_supported",
            occurrence=hunk.id,
        ))
        return self._commit_group(failure, hypotheses, trials, comparisons)

    def propose(
        self, failure: FailureRecord, hypothesis: Hypothesis, test: TestSelection, proposal: ExperimentProposal | None,
    ) -> None:
        revision, profile = self.snapshot.revision, self.profile.id
        trials = [self._baseline(test)]
        comparisons = []
        kind = proposal.kind if proposal else "run_test"
        if kind == "compare_revision":
            if proposal.revision == revision:
                raise PlanError("Choose a comparison revision distinct from the tested revision.")
            self.snapshot.verify_test(proposal.revision, test.node_id, observed=True)
            trials.append(Trial("revision_control", proposal.revision, profile, test))
            comparisons.append(("revision", 0, 1, "The original failure also occurs on the comparison revision."))
        elif kind == "reverse_hunk":
            hunk = self.hunks.get(proposal.hunk_id)
            if hunk is None or hunk != self.choose_hunk(hypothesis):
                raise PlanError("The proposed hunk is unavailable or unrelated to the hypothesis location.")
            self.snapshot.verify_hunk(hunk)
            if not self._reversal(failure, [hypothesis], test, hunk):
                raise PlanError("The reversal and its controls exceed the remaining runner budget.")
            return
        elif kind == "repeat_test":
            trials.extend(Trial("repeat", revision, profile, test, occurrence=run) for run in range(2, proposal.runs + 1))
            comparisons.extend(
                ("repetition", 0, index, "The matching failure repeats under the fixed conditions, weakening the intermittent explanation.")
                for index in range(1, len(trials))
            )
        elif kind == "compare_order":
            if proposal.predecessor == test.node_id:
                raise PlanError("Choose a separate test as the predecessor.")
            self.snapshot.verify_test(revision, proposal.predecessor, observed=False)
            trials[0] = self._baseline(test, expected="observe")
            trials.append(Trial(
                "ordered_control", revision, profile, OrderedSelection(node_ids=[proposal.predecessor, test.node_id]),
                "original_failure_if_supported",
            ))
            comparisons.append(("order", 0, 1, "The target has the same outcome with and without the predecessor."))
        elif kind == "compare_profile":
            alternate = self.profiles.get(proposal.profile_id)
            if alternate is None:
                raise PlanError("The proposed runner profile is outside the approved profile list.")
            changed = [name for name in ("runtime", "dependencies", "settings") if getattr(alternate, name) != getattr(self.profile, name)]
            if len(changed) != 1:
                raise PlanError("Runner profiles must differ in exactly one approved dimension.")
            trials.append(Trial("profile_control", revision, alternate.id, test, "pass_if_supported"))
            comparisons.append((changed[0], 0, 1, "The original failure persists after changing the one runner dimension."))
        elif kind in {"run_file", "run_suite"}:
            if kind == "run_file":
                selection = FileSelection(path=test.node_id.partition("::")[0])
            else:
                selection = SuiteSelection()
            trials.append(Trial("file_control" if kind == "run_file" else "suite_control", revision, profile, selection))
            comparisons.append(("test_scope", 0, 1, "The target has the same outcome under isolated and wider test scope."))
        else:
            comparisons.append(("baseline", 0, 0, "The isolated test does not reproduce the original failure signature."))
        if not self._commit_group(failure, [hypothesis], trials, comparisons):
            raise PlanError("The comparison and its controls exceed the remaining runner budget.")


def build_plan(
    analysis: Analysis, *, budgets: ExperimentBudgets | None = None, profiles: list[RunnerProfile] | None = None,
    profile_id: str = DEFAULT_PROFILE.id, proposals: ProposalSet | None = None,
) -> ExperimentPlan:
    limits = budgets or ExperimentBudgets()
    approved = [DEFAULT_PROFILE] if profiles is None else profiles
    revision = analysis.repository.revision.selected if analysis.repository else None
    available = {
        result.failure_id: [hypothesis for hypothesis in result.hypotheses if hypothesis.failure_id == result.failure_id]
        for result in analysis.hypotheses.failures if result.status == "generated" and result.revision == revision
    } if analysis.hypotheses else {}
    planner = None
    diagnostics = []
    try:
        if limits.diagnosis.invocations == 0 or limits.diagnosis.elapsed_seconds == 0:
            raise PlanError("The diagnosis budget is exhausted.")
        if not any(available.values()):
            raise PlanError("Validated hypotheses for the tested revision are required.")
        planner = Planner(analysis, limits, approved, profile_id)
        by_id = {hypothesis.id: hypothesis for hypotheses in available.values() for hypothesis in hypotheses}
        failures = {failure.id: failure for failure in analysis.failures}
        if proposals is not None:
            seen = set()
            for index, proposal in enumerate(proposals.proposals, 1):
                key = proposal.model_dump_json()
                if key in seen:
                    continue
                seen.add(key)
                try:
                    hypothesis = by_id.get(proposal.hypothesis_id)
                    if hypothesis is None or hypothesis.failure_id not in failures:
                        raise PlanError("The proposal refers to an unknown or out-of-scope hypothesis.")
                    failure = failures[hypothesis.failure_id]
                    planner.propose(failure, hypothesis, planner.observed_test(failure), proposal)
                except PlanError as error:
                    planner.diagnostics.append(f"Proposal {index} rejected. {error}")
        else:
            for failure in analysis.failures:
                hypotheses = available.get(failure.id, [])
                if not hypotheses:
                    continue
                try:
                    planner.automatic(failure, hypotheses, planner.observed_test(failure))
                except PlanError as error:
                    planner.diagnostics.append(f"{failure.id}: {error}")
    except (PlanError, GitError) as error:
        diagnostics.append(str(error))
    actions = list(planner.actions.values()) if planner else []
    used_profiles = {action.profile_id for action in actions}
    comparisons = planner.comparisons if planner else []
    diagnostics.extend(planner.diagnostics if planner else [])
    selected_profiles = [profile for profile in approved if profile.id in used_profiles]
    hunks = list(planner.hunks.values()) if planner else []
    identity = {
        "revision": revision, "budgets": limits.model_dump(mode="json"),
        "actions": [action.model_dump(mode="json") for action in actions],
        "profiles": [profile.model_dump(mode="json") for profile in selected_profiles],
        "comparisons": [comparison.model_dump(mode="json") for comparison in comparisons],
        "hunks": [hunk.model_dump(mode="json") for hunk in hunks],
    }
    return ExperimentPlan(
        id=stable_id("plan", identity), status="ready" if actions else "blocked", investigated_revision=revision,
        budgets=limits, profiles=selected_profiles, hunks=hunks, actions=actions, comparisons=comparisons,
        diagnostics=diagnostics,
        stop_conditions=[
            "Stop when planned controls complete or the diagnosis budget expires.",
            "Stop when the runner cannot verify the revision, test selector, or approved profile.",
            "Treat missing or mismatched baseline evidence as inconclusive.",
        ],
    )
