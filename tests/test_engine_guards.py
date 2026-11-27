"""Static guards on the engine source code.

`model_construct()` and `model_copy(update=...)` skip Pydantic validation, and
validation is where `Service.environment` is redacted. Using them anywhere in
`src/` could let unredacted data out, so this test forbids them. It inspects
the syntax tree, so mentions in comments and docstrings are fine.
"""

import ast
from pathlib import Path

SRC_DIR = Path(__file__).parent.parent / "src"


def find_validation_bypasses(source: str, filename: str) -> list[str]:
    problems = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        if method == "model_construct" or (
            method == "model_copy" and any(kw.arg == "update" for kw in node.keywords)
        ):
            problems.append(f"{filename}:{node.lineno}: {method}")
    return problems


def test_src_does_not_bypass_model_validation() -> None:
    files = sorted(SRC_DIR.rglob("*.py"))
    assert files, f"no Python files found under {SRC_DIR}"

    problems = [
        problem
        for path in files
        for problem in find_validation_bypasses(path.read_text(encoding="utf-8"), str(path))
    ]

    assert problems == []


def test_guard_detects_bypasses() -> None:
    source = (
        "Service.model_construct(name='x')\n"
        "service.model_copy(deep=True, update={'environment': {}})\n"
        "service.model_copy()  # allowed: no update\n"
        '"""model_construct( in a docstring is allowed"""\n'
    )

    assert find_validation_bypasses(source, "example.py") == [
        "example.py:1: model_construct",
        "example.py:2: model_copy",
    ]
