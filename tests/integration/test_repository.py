import json
import subprocess
import sys
from pathlib import Path

import pytest

from ci_agent.analysis import analyze
from ci_agent.investigation.hypotheses import run_hypotheses
from ci_agent.investigation.plan_models import Allowance, ExperimentBudgets, ProposalSet
from ci_agent.investigation.planner import build_plan
from ci_agent.repository import git_objects
from ci_agent.repository.context import TreePaths
from ci_agent.repository.git_objects import Entry
from ci_agent.sandbox.actions import DEFAULT_PROFILE, RunnerProfile
from test_cli import run_cli

SHIPPING = Path(__file__).parents[1] / "fixtures" / "shipping"


def git(repo, *args, input=None):
    result = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-c", "user.name=CI Test",
         "-c", "user.email=ci@example.test", "-c", "commit.gpgsign=false", *args],
        cwd=repo, input=input, capture_output=True, check=True, encoding="utf-8",
    )
    return result.stdout.strip()


@pytest.fixture
def shipping(tmp_path):
    repo = tmp_path / "shipping fixture"
    factory = subprocess.run(
        [sys.executable, SHIPPING / "make_repository.py", repo],
        capture_output=True, encoding="utf-8", check=True,
    )
    metadata = json.loads(factory.stdout)
    return repo, metadata["parent"], metadata["failing"]


def log_with(tmp_path, *header):
    log = tmp_path / "ci.log"
    original = (SHIPPING / "actions.log").read_text(encoding="utf-8")
    log.write_text("\n".join(header) + "\n" + original, encoding="utf-8")
    return log


def test_committed_context_ignores_working_tree_and_index(shipping):
    repo, parent, failing = shipping
    source = repo / "src" / "shipping.py"
    source.write_text("staged source\n", encoding="utf-8")
    git(repo, "add", "src/shipping.py")
    source.write_text("dirty working copy\n", encoding="utf-8")
    before = git(repo, "status", "--porcelain=v1")
    index_before = (repo / ".git" / "index").read_bytes()

    process = run_cli(
        "analyze", "--log", SHIPPING / "actions.log", "--repo", repo, "--revision", failing,
        "--base", parent, "--format", "json",
    )
    assert process.returncode == 0, process.stdout + process.stderr
    result = json.loads(process.stdout)
    assert result["failures"][0]["diagnosis"] == "pending"
    context = result["repository"]
    assert context["revision"]["selected"] == failing
    assert context["revision"]["status"] == "explicit"
    assert context["comparison"]["parents"] == [parent]
    assert context["comparison"]["base"] == parent
    changed = {change["path"]: change for change in context["changes"]}
    assert set(changed) == {"src/shipping.py", "status.txt"}
    hunk, = changed["src/shipping.py"]["hunks"]
    assert (hunk["old_start"], hunk["new_start"]) == (1, 1)
    assert "-    return cents >= 5000" in hunk["lines"]
    assert "+    return cents > 5000" in hunk["lines"]
    assert any(e["kind"] == "test" and e["path"] == "tests/test_shipping.py" for e in context["excerpts"])
    requirement = next(e for e in context["excerpts"] if e["kind"] == "requirement")
    assert "5,000 cents or more" in requirement["text"]
    assert requirement["revision"] == failing
    localization = result["localization"]["failures"][0]
    suspects = localization["suspects"]
    assert suspects[0]["path"] == "src/shipping.py"
    assert suspects[-1]["path"] == "status.txt"
    assert {reason["signal"] for reason in suspects[0]["contributions"]} >= {"changed_line", "import", "called_symbol"}
    refs = {ref["id"]: ref for ref in localization["evidence"]}
    assert any(ref["path"] == "tests/test_shipping.py" and ref["start_line"] == 1 for ref in refs.values())
    assert any(ref["path"] == "src/shipping.py" and ref["base"] == parent for ref in refs.values())
    assert all(identifier in refs for item in suspects for reason in item["contributions"] for identifier in reason["evidence_ids"])
    assert {"test", "requirement", "diff"}.issubset(item["kind"] for item in localization["context"]["items"])
    assert git(repo, "status", "--porcelain=v1") == before
    assert git(repo, "rev-parse", "HEAD") == failing
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert source.read_text(encoding="utf-8") == "dirty working copy\n"
    assert "staged source" not in process.stdout and "dirty working copy" not in process.stdout
    assert "hypotheses" not in result


def test_scripted_shipping_hypotheses_cite_the_diff_and_compete(shipping):
    repo, parent, failing = shipping
    process = run_cli(
        "analyze", "--log", SHIPPING / "actions.log", "--repo", repo, "--revision", failing,
        "--base", parent, "--hypothesize", "scripted", "--format", "json",
    )
    assert process.returncode == 0, process.stdout + process.stderr
    report = json.loads(process.stdout)
    assert report["failures"][0]["diagnosis"] == "pending"
    result, = report["hypotheses"]["failures"]
    comparison, expectation = result["hypotheses"]
    assert result["status"] == "generated" and result["model"] == "shipping-fixture-v1"
    assert comparison["location"]["path"] == "src/shipping.py"
    assert expectation["location"]["path"] == "tests/test_shipping.py"
    assert comparison["prediction"]["expected_observation"] != expectation["prediction"]["expected_observation"]
    assert expectation["conflicting_evidence_ids"]
    known = {ref["id"] for ref in report["localization"]["failures"][0]["evidence"]}
    for explanation in (comparison, expectation):
        assert set(explanation["supporting_evidence_ids"] + explanation["conflicting_evidence_ids"]) <= known


def test_shipping_experiment_cli_emits_four_controls_and_a_resumable_checkpoint(shipping, tmp_path):
    repo, parent, failing = shipping
    state = tmp_path / "shipping-plan.sqlite"
    process = run_cli(
        "analyze", "--log", SHIPPING / "actions.log", "--repo", repo, "--revision", failing, "--base", parent,
        "--hypothesize", "scripted", "--plan", "--plan-state", state, "--format", "json",
    )
    assert process.returncode == 0, process.stdout + process.stderr
    report = json.loads(process.stdout)
    plan = report["experiment_plan"]
    actions = plan["actions"]
    assert plan["mode"] == "dry_run" and plan["status"] == "ready"
    assert [action["role"] for action in actions] == ["baseline", "revision_control", "hunk_reversal", "restored_baseline"]
    assert [action["revision"] for action in actions] == [failing, parent, failing, failing]
    assert len({action["selection"]["node_id"] for action in actions}) == 1
    assert len({action["profile_id"] for action in actions}) == 1
    assert {hunk["id"] for hunk in plan["hunks"]} >= {actions[2]["hunk_id"]}
    assert plan["comparisons"][1]["factor"] == "hunk"
    assert plan["comparisons"][1]["restored_control_id"] == actions[3]["id"]
    assert "persists" in plan["comparisons"][1]["falsifier"]
    assert report["failures"][0]["diagnosis"] == "pending"
    resumed = run_cli("plan", "--state", state, "--format", "json")
    assert resumed.returncode == 0, resumed.stderr
    resume_report = json.loads(resumed.stdout)
    assert resume_report["experiment_plan"] == plan
    assert resume_report["experiment_progress"]["next_action"] == actions[0]["id"]
    assert resume_report["experiment_progress"]["invocations_used"] == 0


def test_proposals_validate_order_repeats_profiles_and_revision_against_snapshot(shipping):
    repo, parent, failing = shipping
    analysis = analyze(SHIPPING / "actions.log", repo=repo, revision=failing, base=parent)
    analysis.hypotheses = run_hypotheses(analysis, "scripted")
    hypothesis_id = analysis.hypotheses.failures[0].hypotheses[0].id
    proposal = {
        "kind": "compare_order", "hypothesis_id": hypothesis_id, "predecessor": "tests/test_shipping.py::test_below_threshold",
    }
    profiles = [
        DEFAULT_PROFILE,
        RunnerProfile(id="variant", runtime=DEFAULT_PROFILE.runtime, dependencies=DEFAULT_PROFILE.dependencies, settings="alternate"),
    ]
    plan = build_plan(analysis, profiles=profiles, proposals=ProposalSet.model_validate({"proposals": [
        proposal, proposal.copy(), {"kind": "repeat_test", "hypothesis_id": hypothesis_id, "runs": 3},
        {"kind": "compare_profile", "hypothesis_id": hypothesis_id, "profile_id": "variant"},
        {"kind": "compare_revision", "hypothesis_id": hypothesis_id, "revision": "b" * 40},
        {"kind": "reverse_hunk", "hypothesis_id": hypothesis_id, "hunk_id": "hunk-" + "b" * 24},
        {"kind": "compare_order", "hypothesis_id": hypothesis_id, "predecessor": "--help"},
        {"kind": "run_file", "hypothesis_id": hypothesis_id},
        {"kind": "run_suite", "hypothesis_id": hypothesis_id},
    ]}))
    ordered, = [action for action in plan.actions if action.selection.kind == "ordered"]
    assert ordered.selection.node_ids == [proposal["predecessor"], "tests/test_shipping.py::test_exact_threshold"]
    repeats = [action for action in plan.actions if action.role == "repeat"]
    assert len({action.id for action in repeats}) == 2
    assert {(action.profile_id, action.revision) for action in repeats} == {("pytest-default", failing)}
    assert any(comparison.factor == "settings" for comparison in plan.comparisons)
    assert {"file", "suite"} <= {action.selection.kind for action in plan.actions}
    assert len(plan.diagnostics) == 3
    assert any("outside the captured comparison" in note for note in plan.diagnostics)
    assert any("hunk is unavailable" in note for note in plan.diagnostics)
    assert any("selector is unsupported" in note for note in plan.diagnostics)


def test_tight_budget_reserves_reversal_and_restored_control(shipping):
    repo, parent, failing = shipping
    analysis = analyze(SHIPPING / "actions.log", repo=repo, revision=failing, base=parent)
    analysis.hypotheses = run_hypotheses(analysis, "scripted")
    limited = ExperimentBudgets(diagnosis=Allowance(invocations=3, elapsed_seconds=600, refinements=2))
    preview = build_plan(analysis, budgets=limited)
    assert [action.role for action in preview.actions] == ["baseline", "hunk_reversal", "restored_baseline"]
    assert build_plan(analysis, budgets=limited) == preview
    empty = ExperimentBudgets(diagnosis=Allowance(invocations=0, elapsed_seconds=600, refinements=0))
    exhausted = build_plan(analysis, budgets=empty)
    assert exhausted.status == "blocked" and exhausted.actions == []
    assert "exhausted" in exhausted.diagnostics[0]


def test_cli_plan_reports_missing_hypotheses_without_approving_actions():
    process = run_cli("analyze", "--log", SHIPPING / "actions.log", "--plan", "--format", "json")
    assert process.returncode == 1, process.stderr
    result = json.loads(process.stdout)
    assert result["experiment_plan"]["status"] == "blocked"
    assert result["experiment_plan"]["actions"] == []
    assert result["failures"][0]["diagnosis"] == "pending"


def test_log_revision_conflict_retains_log_and_labels_snapshot(tmp_path, shipping):
    repo, parent, failing = shipping
    log = log_with(tmp_path, f"Tested commit: {failing}")
    result = analyze(log, repo=repo, revision=parent)
    context = result.repository
    assert result.completeness == "partial"
    assert context.revision.selected == parent
    assert context.revision.status == "conflict"
    assert context.revision.observed[0].line == 1
    assert result.failures[0].diagnosis == "pending"
    assert any("conflicts" in note for note in context.diagnostics)
    assert result.localization.failures[0].status == "revision_conflict"
    assert result.localization.failures[0].suspects == []
    assert all(item.kind == "failure" for item in result.localization.failures[0].context.items)


def test_pr_base_is_distinct_from_parent_and_explicit_base(tmp_path, shipping):
    repo, parent, failing = shipping
    (repo / "notes.md").write_text("Later commit\n", encoding="utf-8")
    git(repo, "add", "notes.md")
    git(repo, "commit", "--quiet", "-m", "Add notes")
    current = git(repo, "rev-parse", "HEAD")
    log = log_with(tmp_path, f"Tested commit: {current}", f"PR base SHA: {parent}")
    result = analyze(log, repo=repo)
    assert result.repository.revision.selection == "log"
    assert result.repository.revision.status == "matched"
    assert result.repository.comparison.parents == [failing]
    assert result.repository.comparison.pr_base == result.repository.comparison.base == parent
    assert result.repository.comparison.selection == "pr_base"
    explicit = analyze(log, repo=repo, base=failing).repository.comparison
    assert explicit.base == failing and explicit.pr_base == parent


def test_head_is_only_an_exploratory_snapshot(shipping):
    repo, _, failing = shipping
    result = analyze(SHIPPING / "actions.log", repo=repo)
    assert result.completeness == "partial"
    assert result.repository.revision.selected == failing
    assert result.repository.revision.status == "unbound"


def test_missing_parent_and_missing_revision_have_separate_diagnostics(tmp_path, shipping):
    repo, parent, failing = shipping
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "--quiet", "--depth", "1", repo.as_uri(), str(shallow))
    missing_parent = analyze(SHIPPING / "actions.log", repo=shallow, revision=failing)
    assert missing_parent.repository.comparison.parents == [parent]
    assert missing_parent.repository.comparison.base is None
    assert any("first parent is missing" in note for note in missing_parent.repository.diagnostics)
    missing_revision = analyze(SHIPPING / "actions.log", repo=shallow, revision=parent)
    assert missing_revision.repository.revision.selected is None
    assert missing_revision.repository.revision.status == "unavailable"
    assert any("requested revision" in note for note in missing_revision.repository.diagnostics)
    assert missing_revision.failures


@pytest.mark.parametrize("prefix", [r"D:\a\shipping\shipping", "/home/runner/work/shipping/shipping"])
def test_runner_paths_map_to_the_tracked_test(tmp_path, shipping, prefix):
    repo, _, failing = shipping
    log = tmp_path / "absolute.log"
    original = (SHIPPING / "actions.log").read_text(encoding="utf-8")
    runner_path = prefix + (r"\tests\test_shipping.py" if "\\" in prefix else "/tests/test_shipping.py")
    log.write_text(original.replace("tests/test_shipping.py", runner_path), encoding="utf-8")
    context = analyze(log, repo=repo, revision=failing).repository
    assert len(context.mappings) == 2
    assert {mapping.path for mapping in context.mappings} == {"tests/test_shipping.py"}


def test_ambiguous_and_escaping_paths_stay_unresolved():
    paths = TreePaths({
        "one/tests/test_shipping.py": Entry("oid", "100644"),
        "two/tests/test_shipping.py": Entry("oid", "100644"),
        "linked": Entry("oid", "120000"),
    })
    assert paths.match("/tmp/tests/test_shipping.py") == (None, None, "ambiguous")
    assert paths.match("../one/tests/test_shipping.py") == (None, None, "unsafe_path")
    assert paths.match("/tmp/linked/one/tests/test_shipping.py") == (None, None, "unsafe_path")
    assert paths.match("two/tests/test_shipping.py")[0] == "two/tests/test_shipping.py"


def test_unsafe_objects_and_redacted_values_are_omitted(tmp_path, shipping):
    repo, _, failing = shipping
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_FILE_CONTENT", encoding="utf-8")
    (repo / "binary.dat").write_bytes(b"\x00BINARY_FILE_CONTENT")
    (repo / "large.txt").write_bytes(b"W" * (git_objects.BLOB_LIMIT + 1))
    (repo / ".env").write_text("WHATEVER=ENTIRE_ENV_VALUE", encoding="utf-8")
    (repo / "settings.py").write_text('API_TOKEN = "TOKEN_VALUE_FROM_SOURCE"\n', encoding="utf-8")
    workflow = repo / ".github/workflows/tests.yml"
    workflow.write_text(workflow.read_text().replace("test-region", "WORKFLOW_ENV_VALUE"), encoding="utf-8")
    git(repo, "add", "--all")
    oid = git(repo, "hash-object", "-w", "--stdin", input=outside.as_posix())
    git(repo, "update-index", "--add", "--cacheinfo", f"120000,{oid},test_link.py")
    git(repo, "commit", "--quiet", "-m", "Add inspection edge cases")
    head = git(repo, "rev-parse", "HEAD")
    context = analyze(SHIPPING / "actions.log", repo=repo, revision=head, base=failing).repository
    rendered = context.model_dump_json()
    for hidden in (
        "OUTSIDE_FILE_CONTENT", "BINARY_FILE_CONTENT", "TOKEN_VALUE_FROM_SOURCE",
        "ENTIRE_ENV_VALUE", "WORKFLOW_ENV_VALUE", outside.as_posix(),
    ):
        assert hidden not in rendered
    issues = {change.path: change.issue for change in context.changes}
    assert issues["test_link.py"] == "symlink"
    assert issues["binary.dat"] == "binary"
    assert issues["large.txt"] == "oversized"
    assert issues[".env"] == "sensitive_file"
    assert "[REDACTED]" in rendered and "SHIPPING_REGION" in rendered


def test_declared_environment_and_observed_presence_have_provenance(tmp_path, shipping):
    repo, _, failing = shipping
    log = log_with(
        tmp_path, "platform linux -- Python 3.13.2, pytest-9.0.0",
        "2026-01-01T08:00:01.0000000Z env:",
        "2026-01-01T08:00:01.0000000Z   REGION: configuration error OBSERVED_ENV_VALUE",
    )
    result = analyze(log, repo=repo, revision=failing)
    context = result.repository
    observed = {(fact.kind, fact.value, fact.line) for fact in context.environment.observed}
    assert ("python", "3.13.2", 1) in observed
    assert ("variable", "REGION", 3) in observed
    assert "OBSERVED_ENV_VALUE" not in result.model_dump_json()
    assert len(result.failures) == 1
    assert any(
        entry.kind == "python" and entry.value == "3.12" and entry.path == ".github/workflows/tests.yml"
        for entry in context.environment.declared
    )
    assert context.environment.differences == ["Observed Python 3.13.2 differs from the workflow's Python 3.12."]


def test_read_only_analysis_of_bad_repo_and_usage(tmp_path):
    process = run_cli("analyze", "--log", SHIPPING / "actions.log", "--repo", tmp_path, "--format", "json")
    assert process.returncode == 1
    assert json.loads(process.stdout)["failures"]
    process = run_cli("analyze", "--log", SHIPPING / "actions.log", "--base", "HEAD")
    assert process.returncode == 2
    assert "repository is required" in process.stderr
