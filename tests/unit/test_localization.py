from ci_agent.localization.ranking import MAX_CONTEXT_CHARS, MAX_CONTEXT_ITEMS, localize
from ci_agent.models import Evidence, FailureRecord, Observation
from ci_agent.repository.models import (
    Change, Comparison, Excerpt, Hunk, PathMapping, RepositoryContext, RevisionBinding,
)


def failure(*evidence):
    return FailureRecord(
        id="failure-1", signature="fixture", category="test", test_id="test_order.py::test_threshold",
        observations=[Observation(evidence=list(evidence))], missing=[],
    )


def change(path, *rows):
    return Change(
        path=path, status="modified", before_mode="100644", after_mode="100644",
        hunks=[Hunk(old_start=10, old_count=2, new_start=10, new_count=2, lines=list(rows))],
    )


def context(**kwargs):
    return RepositoryContext(
        revision=RevisionBinding(selected="a" * 40, selection="explicit", status="explicit"),
        comparison=Comparison(base="b" * 40, selection="explicit"), **kwargs,
    )


def test_repeated_frames_do_not_change_score_and_ties_use_path_order():
    frame = PathMapping(
        failure_id="failure-1", kind="frame", path="test_order.py", observed_path="test_order.py",
        observed_line=10, evidence_location="line 2",
    )
    snapshot = context(
        mappings=[frame],
        changes=[change("z.py", "-old", "+new"), change("a.py", "-old", "+new"), change("test_order.py", "-old", "+new")],
    )
    log = failure(Evidence(source="log", location="line 2", excerpt="test_order.py:10: in test_threshold"))
    first = localize([log], snapshot)
    repeated = snapshot.model_copy(update={"mappings": [frame, frame.model_copy(update={"evidence_location": "line 9"})]})
    again = localize([log], repeated)
    assert first == again
    ranked = first.failures[0]
    assert [item.path for item in ranked.suspects] == ["test_order.py", "a.py", "z.py"]
    assert ranked.suspects[0].score == 13
    assert len({reason.signal for reason in ranked.suspects[0].contributions}) == 3


def test_hunk_context_line_is_not_a_changed_traceback_line():
    snapshot = context(
        mappings=[PathMapping(
            failure_id="failure-1", kind="frame", path="test_order.py", observed_path="test_order.py", observed_line=10,
        )],
        changes=[change("test_order.py", " unchanged", "-old", "+new")],
    )
    suspect, = localize([failure()], snapshot).failures[0].suspects
    assert {reason.signal for reason in suspect.contributions} == {"stack_frame", "changed_file"}


def test_context_is_bounded_and_every_published_reference_resolves():
    snapshot = context(excerpts=[
        Excerpt(path="README.md", revision="a" * 40, kind="requirement", start_line=4, end_line=4, text="Rule " * 1000),
    ])
    record = failure(*(Evidence(source="log", location=f"line {n}", excerpt="failure " * 1000) for n in range(50)))
    answer, = localize([record], snapshot).failures
    assert answer.status == "no_candidates"
    assert answer.context.omitted_items > 0
    assert answer.context.truncated_items > 0
    assert len(answer.context.items) <= MAX_CONTEXT_ITEMS
    assert sum(len(item.text) for item in answer.context.items) <= MAX_CONTEXT_CHARS
    assert {item.evidence_id for item in answer.context.items} == {ref.id for ref in answer.evidence}


def test_evidence_and_ranking_are_deterministic_with_no_candidates():
    snapshot = context()
    result = localize([failure()], snapshot)
    assert result.model_dump_json() == localize([failure()], snapshot).model_dump_json()
    assert result.failures[0].suspects == []
    assert result.failures[0].diagnostics == ["No tracked files had usable evidence for this failure."]
