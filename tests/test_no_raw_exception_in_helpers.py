"""CI guard: helpers must not embed raw exception text in returned values.

Route handlers are covered by PR #1699. This catches the gap that keep
coming back: non-route helpers (cockpit builders, summarizers) that put
`str(exc)` / f"{exc}" into a return value, including when the text is
stored in a local first and then returned.

Fixed by hand in #1663 (cockpit section builders) and #1665 (panel
summarizers). This test fails when a helper adds a new one.

Fix: log with logger.exception(...) and return fixed user-facing copy
(or public_error for API-shaped dicts). Do not interpolate the exception.

Sites that already leaked when this guard landed are listed in
tests/raw_exception_helper_baseline.json. The list may only shrink.
"""

from __future__ import annotations

import ast
import json
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = REPO_ROOT / "tests" / "raw_exception_helper_baseline.json"
SCAN_ROOTS = ("internal", "server.py", "asgi_entry.py")
ROUTE_METHODS = {
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "head",
    "options",
    "api_route",
    "websocket",
}

FIX_HINT = (
    "Log with logger.exception(...) and return fixed user-facing copy "
    "(or internal.api_errors.public_error('<code>')). Do not put the "
    "exception object or its text into the return value."
)


def _is_route(fn: ast.AST) -> bool:
    for dec in getattr(fn, "decorator_list", []):
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
            if dec.func.attr in ROUTE_METHODS:
                return True
    return False


def _uses(node: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))


def _taint_from_assign(stmt: ast.AST, exc_name: str, tainted: set[str]) -> None:
    if not isinstance(stmt, (ast.Assign, ast.AnnAssign)):
        return
    value = stmt.value
    if value is None:
        return
    if _uses(value, exc_name) or any(_uses(value, t) for t in tainted):
        targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
        for target in targets:
            if isinstance(target, ast.Name):
                tainted.add(target.id)


def _leaks_in_handler(handler: ast.ExceptHandler):
    name = handler.name
    if not name:
        return
    tainted = {name}
    for stmt in handler.body:
        _taint_from_assign(stmt, name, tainted)
        for node in ast.walk(stmt):
            if isinstance(node, ast.Return) and node.value is not None:
                if any(_uses(node.value, t) for t in tainted):
                    yield node.lineno


def find_helper_leaks(root: Path = REPO_ROOT):
    """Return [(relpath, function, lineno)] for helper return leaks."""
    files = []
    for entry in SCAN_ROOTS:
        path = root / entry
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(sorted(path.rglob("*.py")))
    leaks = []
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        rel = path.relative_to(root).as_posix()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if _is_route(fn):
                continue
            lines = set()
            for node in ast.walk(fn):
                if isinstance(node, ast.ExceptHandler):
                    lines.update(_leaks_in_handler(node))
            for lineno in sorted(lines):
                leaks.append((rel, fn.name, lineno))
    return leaks


def _baseline() -> Counter:
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    return Counter({key: int(n) for key, n in data.items()})


def _count(leaks) -> Counter:
    return Counter(f"{rel}::{fn}" for rel, fn, _ in leaks)


def test_no_new_raw_exception_text_in_helper_returns():
    baseline = _baseline()
    leaks = find_helper_leaks()
    current = _count(leaks)
    new = sorted(
        {
            f"{rel}:{lineno} in {fn}()"
            for rel, fn, lineno in leaks
            if current[f"{rel}::{fn}"] > baseline.get(f"{rel}::{fn}", 0)
        }
    )
    assert not new, (
        "Helper returns raw exception text to its caller "
        "(which may reach the client):\n  "
        + "\n  ".join(new)
        + "\n"
        + FIX_HINT
    )


def test_helper_baseline_only_lists_sites_that_still_leak():
    baseline = _baseline()
    current = _count(find_helper_leaks())
    stale = sorted(k for k, n in baseline.items() if current.get(k, 0) < n)
    assert not stale, (
        "These helpers no longer leak (or leak less). Lower or delete their "
        "entries in tests/raw_exception_helper_baseline.json so the list "
        "keeps shrinking:\n  "
        + "\n  ".join(stale)
    )


def test_guard_catches_pre_1663_cockpit_builder_pattern():
    """The #1663 cockpit builders put f\"... {_exc}\" in the return."""
    sample = '''
def _build_council_picks():
    try:
        return {"ok": True}
    except Exception as _exc:
        return {"summary": f"panel error: {_exc}", "status": "unavailable"}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                if isinstance(node, ast.ExceptHandler):
                    leaks.extend(_leaks_in_handler(node))
    assert len(leaks) == 1


def test_guard_catches_stored_then_returned_exception_text():
    sample = '''
def summarize_picks_lite():
    try:
        return load()
    except Exception as exc:
        msg = f"Pick snapshot unavailable: {exc}"
        return {"sentences": [msg], "degraded": True}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                if isinstance(node, ast.ExceptHandler):
                    leaks.extend(_leaks_in_handler(node))
    assert len(leaks) == 1
