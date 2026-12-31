"""dl-ui's modules and packages import one way, from the top down (docs/PLAN.md)."""

import ast
from collections.abc import Iterator
from pathlib import Path

import dlui

SRC = Path(dlui.__file__).parent
# Each imports only what's after it; and what isn't here, which imports none of these
ORDER = """__main__ app api services auth queue disk configs store media downloaders filehosts
config proxies jail""".split()


def _imports(code: ast.AST) -> Iterator[tuple[str, int]]:
    """What's imported, and in which line: in functions too, but not for types alone."""
    for node in ast.iter_child_nodes(code):
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING":
            continue
        if isinstance(node, ast.ImportFrom):
            assert not node.level  # (they're absolute)
            yield from ((f"{node.module}.{name.name}", node.lineno) for name in node.names)
        elif isinstance(node, ast.Import):
            yield from ((name.name, node.lineno) for name in node.names)
        yield from _imports(node)


def test_each_imports_only_what_is_after_it():
    """Inside a function, nothing else would tell: dl-ui starts all the same."""

    def place(name: str) -> int:
        return ORDER.index(name) if name in ORDER else len(ORDER)

    wrong = [
        f"{path.relative_to(SRC)}:{line} imports {name}"
        for path in sorted(SRC.rglob("*.py"))
        for name, line in _imports(ast.parse(path.read_text()))
        if name.startswith("dlui.")
        and place(name.split(".")[1]) < place(path.relative_to(SRC).parts[0].removesuffix(".py"))
    ]
    assert not wrong
