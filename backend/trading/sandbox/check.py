"""Reads strategy code before it is run, and refuses what a strategy has no use for.

This is not what keeps the system safe: the code runs in a container without a network,
secrets or files. It catches mistakes early and explains them.
"""

import ast

LONGEST = 60_000
MODULES = frozenset(
    {
        "collections", "dataclasses", "datetime", "enum", "functools", "itertools", "lab",
        "math", "numpy", "operator", "pandas", "scipy", "statistics", "talib", "typing",
    }
)  # fmt: skip
_NAMES = frozenset(
    {
        "__import__", "breakpoint", "compile", "delattr", "eval", "exec", "exit", "getattr",
        "globals", "help", "input", "locals", "memoryview", "open", "quit", "setattr", "vars",
    }
)  # fmt: skip
_ATTRIBUTES = frozenset(
    {
        "ctypeslib", "eval", "f2py", "fromfile", "fromregex", "genfromtxt", "io", "load",
        "loadtxt", "memmap", "os", "query", "save", "savetxt", "savez", "subprocess", "sys",
        "tofile",
    }
)  # fmt: skip


class BadCode(ValueError):
    """Safe to show to the user, and useful to the AI that has to correct it."""


def check(code: str) -> None:
    if len(code) > LONGEST:
        raise BadCode(f"The code is longer than {LONGEST:,} characters")
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError) as exc:
        line = getattr(exc, "lineno", None)
        where = f" in line {line}" if line else ""
        raise BadCode(f"It is not valid Python{where}: {getattr(exc, 'msg', exc)}") from None
    for node in ast.walk(tree):
        if (problem := _problem(node)) is not None:
            raise BadCode(f"Line {getattr(node, 'lineno', '?')}: {problem}")
    names = {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    }
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    if "inputs" not in names:
        raise BadCode("It needs a dictionary named inputs")
    if "strategy" not in functions or len(functions["strategy"].args.args) != 2:
        raise BadCode("It needs a function strategy(bars, p)")


def _problem(node: ast.AST) -> str | None:
    match node:
        case ast.Import(names=names):
            for name in names:
                if name.name.partition(".")[0] not in MODULES:
                    return f"{name.name} cannot be used here"
        case ast.ImportFrom(module=module, level=level):
            if level or (module or "").partition(".")[0] not in MODULES:
                return f"{module or 'this module'} cannot be used here"
        case ast.Name(id=name) if name in _NAMES or name.startswith("__"):
            return f"{name} cannot be used here"
        case ast.Attribute(attr=name):
            if (
                name.startswith("__")
                or name in _ATTRIBUTES
                or name.startswith(("read_", "to_csv", "to_pickle", "to_sql", "to_parquet"))
            ):
                return f".{name} cannot be used here"
        case ast.AsyncFunctionDef() | ast.Await() | ast.Global():
            return "async code and global variables cannot be used here"
    return None
