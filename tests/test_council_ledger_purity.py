"""PR-A purity AST guard (test 15)."""

from __future__ import annotations


def _published_scored_rows(netuid: int) -> list:
    return [{"netuid": netuid, "total_score": 1.0, "is_tradable": True}]


import ast
from pathlib import Path

import pytest

_FORBIDDEN_ROOTS = {
    "os",
    "time",
    "sqlite3",
    "open",
    "requests",
    "httpx",
}
_FORBIDDEN_ATTRS = {"now"}


def _imports_forbidden(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in _FORBIDDEN_ROOTS:
                    hits.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] in _FORBIDDEN_ROOTS:
                hits.append(f"from {node.module}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_ROOTS:
                hits.append(f"call {node.func.id}()")
            if isinstance(node.func, ast.Attribute):
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "datetime"
                    and node.func.attr in _FORBIDDEN_ATTRS
                ):
                    hits.append("datetime.now()")
    return hits


def test_purity_ast():
    root = Path("internal/council_ledger")
    grading = root / "grading.py"
    offenders = _imports_forbidden(grading)
    assert not offenders, f"grading.py forbidden imports: {offenders}"
    scorer = root / "scorer.py"
    if scorer.exists():
        assert not _imports_forbidden(scorer)
