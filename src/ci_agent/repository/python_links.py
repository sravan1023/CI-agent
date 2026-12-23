"""Resolve simple Python imports and calls from bounded Git blobs using ASTs."""

import ast
from dataclasses import dataclass
from pathlib import PurePosixPath

from ci_agent.models import FailureRecord
from ci_agent.repository.content import Content, display, excerpt
from ci_agent.repository.git_objects import Entry
from ci_agent.repository.models import Excerpt, PythonLink, RepositoryContext

MAX_LINKS = 96
MAX_PARSED_FILES = 64
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class Import:
    line: int
    binding: str
    target: str
    member: str | None = None


def find_test_function(module: ast.Module, selector: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    parts = selector.split("[", 1)[0].split("::")
    body = module.body
    for index, part in enumerate(parts):
        node_types = _FUNCTIONS if index == len(parts) - 1 else (ast.ClassDef,)
        matches = [node for node in body if isinstance(node, node_types) and node.name == part]
        if len(matches) != 1:
            return None
        if index == len(parts) - 1:
            return matches[0]
        body = matches[0].body
    return None


def _scope_nodes(statements: list[ast.stmt]):
    pending = list(reversed(statements))
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, (*_FUNCTIONS, ast.ClassDef, ast.Lambda)):
            pending.extend(reversed(list(ast.iter_child_nodes(node))))


def _rebound_names(nodes) -> set[str]:
    names = set()
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (*_FUNCTIONS, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            names.add(node.name)
    return names


def _dotted(node: ast.expr) -> str | None:
    attributes = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return ".".join([node.id, *reversed(attributes)])


class PythonSources:
    def __init__(self, tree: dict[str, Entry], content: Content):
        self.tree = tree
        self.content = content
        self.parsed: dict[str, ast.Module | None] = {}
        self.limited = False

    def module(self, path: str) -> ast.Module | None:
        if path in self.parsed:
            return self.parsed[path]
        if len(self.parsed) >= MAX_PARSED_FILES:
            self.limited = True
            return None
        source = self.content.read(path, self.tree[path])
        result = None
        if not source.issue:
            try:
                result = ast.parse("".join(source.raw))
            except (SyntaxError, ValueError, RecursionError):
                pass
        self.parsed[path] = result
        return result

    def resolve(self, module: str, importer: str, level: int = 0) -> str | None:
        relative = module.replace(".", "/")
        if level:
            parents = PurePosixPath(importer).parent.parts
            if level > len(parents):
                return None
            root = parents[:len(parents) - level + 1]
            stems = ["/".join((*root, relative)).rstrip("/")]
        elif relative:
            stems = [relative, "src/" + relative]
        else:
            return None
        candidates = sorted({
            path for stem in stems for path in (stem + ".py", stem + "/__init__.py")
            if path in self.tree and self.tree[path].is_file
        })
        return candidates[0] if len(candidates) == 1 else None

    def imports(self, statements: list[ast.stmt], importer: str):
        for statement in statements:
            if isinstance(statement, ast.Import):
                for name in statement.names:
                    target = self.resolve(name.name, importer)
                    if target is not None:
                        yield Import(statement.lineno, name.asname or name.name, target)
            if isinstance(statement, ast.ImportFrom):
                module = statement.module or ""
                for name in statement.names:
                    if name.name == "*":
                        continue
                    submodule = ".".join(part for part in (module, name.name) if part)
                    target = self.resolve(submodule, importer, statement.level)
                    if target is not None:
                        yield Import(statement.lineno, name.asname or name.name, target)
                    elif module and (target := self.resolve(module, importer, statement.level)):
                        yield Import(statement.lineno, name.asname or name.name, target, name.name)


def _links(failure: FailureRecord, importer: str, sources: PythonSources):
    module = sources.module(importer)
    if module is None or not failure.test_id:
        return
    _, _, selector = failure.test_id.partition("::")
    function = find_test_function(module, selector)
    if function is None:
        return
    body = function.body
    nodes = list(_scope_nodes(body))
    calls: dict[str, list[int]] = {}
    rebound = _rebound_names(nodes) | _rebound_names(_scope_nodes(module.body))
    rebound.update(node.arg for node in ast.walk(function.args) if isinstance(node, ast.arg))
    referenced = set()
    local_imports = {node.lineno for node in body if isinstance(node, (ast.Import, ast.ImportFrom))}
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            referenced.add(node.id)
        if isinstance(node, ast.Call) and (name := _dotted(node.func)):
            calls.setdefault(name, []).append(node.lineno)
    imports = list(dict.fromkeys(sources.imports([*module.body, *body], importer)))
    for imported in imports:
        root = imported.binding.split(".", 1)[0]
        if imported.target == importer or (root not in referenced and imported.line not in local_imports):
            continue
        arguments = dict(
            failure_id=failure.id, importer=display(importer), import_line=imported.line, target=display(imported.target),
        )
        bindings = [candidate for candidate in imports if candidate.binding == imported.binding]
        if len(bindings) != 1 or root in rebound:
            yield PythonLink(**arguments)
            continue
        targets = []
        for name, locations in sorted(calls.items()):
            if imported.member is not None and name == imported.binding:
                targets.append((imported.member, min(locations)))
            elif imported.member is None and name.startswith(imported.binding + "."):
                symbol = name.removeprefix(imported.binding + ".")
                if "." not in symbol:
                    targets.append((symbol, min(locations)))
        if not targets:
            yield PythonLink(**arguments)
            continue
        target_module = sources.module(imported.target)
        definitions = target_module.body if target_module else []
        for symbol, call_line in targets:
            matches = [node for node in definitions if isinstance(node, _FUNCTIONS) and node.name == symbol]
            definition = matches[0] if len(matches) == 1 else None
            yield PythonLink(
                **arguments, call_line=call_line, symbol=display(symbol),
                start_line=min([definition.lineno, *(item.lineno for item in definition.decorator_list)]) if definition else None,
                end_line=definition.end_lineno if definition else None,
            )


def inspect_python_links(
    failures: list[FailureRecord], context: RepositoryContext, tree: dict[str, Entry], content: Content,
) -> tuple[list[PythonLink], list[Excerpt], bool]:
    sources = PythonSources(tree, content)
    links = []
    excerpts = []
    failure_by_id = {failure.id: failure for failure in failures}
    for mapping in context.mappings:
        path = mapping.path
        if mapping.kind != "test" or mapping.issue or not path or path not in tree or not path.endswith(".py"):
            continue
        for link in _links(failure_by_id[mapping.failure_id], path, sources):
            if len(links) == MAX_LINKS:
                return links, excerpts, True
            links.append(link)
            target_center = link.start_line
            if target_center is not None and link.target in tree:
                item = excerpt(content.read(link.target, tree[link.target]), link.target, context.revision.selected, "source", target_center)
                if item is not None and item not in excerpts:
                    excerpts.append(item)
    return links, excerpts, sources.limited
