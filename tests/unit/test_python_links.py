from ci_agent.models import FailureRecord
from ci_agent.repository.content import FileText
from ci_agent.repository.git_objects import Entry
from ci_agent.repository.models import PathMapping, RepositoryContext, RevisionBinding
from ci_agent.repository.python_links import inspect_python_links


class FixtureContent:
    def __init__(self, sources):
        self.sources = sources

    def read(self, path, _entry):
        return FileText(self.sources[path].splitlines(keepends=True), self.sources[path].splitlines(), [])


def inspect(source):
    test = "tests/test_rule.py"
    sources = {test: source, "src/rule.py": "raise RuntimeError('static input')\n\ndef allowed():\n    return False\n"}
    tree = {path: Entry("unused", "100644") for path in sources}
    context = RepositoryContext(
        revision=RevisionBinding(selected="a" * 40, status="explicit"),
        mappings=[PathMapping(failure_id="failure-1", kind="test", observed_path=test, path=test)],
    )
    failure = FailureRecord(
        id="failure-1", signature="test", category="test", test_id=test + "::test_rule", observations=[], missing=[],
    )
    return inspect_python_links([failure], context, tree, FixtureContent(sources))[0]


def test_direct_alias_resolves_to_a_committed_function_without_executing_it():
    link, = inspect("from rule import allowed as check\n\ndef test_rule():\n    assert check()\n")
    assert link.target == "src/rule.py"
    assert (link.import_line, link.call_line, link.symbol, link.start_line, link.end_line) == (1, 4, "allowed", 3, 4)


def test_shadowed_alias_has_no_direct_call_signal():
    link, = inspect("from rule import allowed as check\n\ndef test_rule(check):\n    assert check()\n")
    assert link.target == "src/rule.py"
    assert link.call_line is None and link.symbol is None


def test_function_defined_inside_test_is_not_a_call_from_the_test_body():
    links = inspect(
        "from rule import allowed\n\ndef test_rule():\n    def deferred():\n        return allowed()\n    assert False\n",
    )
    assert links == []
