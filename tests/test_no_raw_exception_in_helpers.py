"""CI guard: helpers must not embed raw exception text in returned values.

Route handlers are covered by PR #1699. This catches the gap that keeps
coming back: non-route helpers (cockpit builders, summarizers) that put
`str(exc)` / f"{exc}" into a return value, including when the text is
stored in a local first (even inside nested if/for/with) and then returned.

Fixed by hand in #1663 (cockpit section builders) and #1665 (panel
summarizers). This test fails when a helper adds a new one.

Fix: log with logger.exception(...) and return fixed user-facing copy
(or public_error for API-shaped dicts). Do not interpolate the exception.

Sites that already leaked when this guard landed are listed in
tests/raw_exception_helper_baseline.json as path::fn::lineno keys.
The list may only shrink.
"""

from __future__ import annotations

import ast
import json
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


def _collect_tainted(handler: ast.ExceptHandler) -> set[str]:
    """Names that hold the exception (or text derived from it) in this handler."""
    name = handler.name
    if not name:
        return set()
    tainted = {name}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(handler):
            if isinstance(node, ast.Assign):
                value = node.value
                targets = node.targets
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                value = node.value
                targets = [node.target]
            else:
                continue
            if not (_uses(value, name) or any(_uses(value, t) for t in tainted)):
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id not in tainted:
                    tainted.add(target.id)
                    changed = True
    return tainted


def _leaks_in_handler(handler: ast.ExceptHandler):
    tainted = _collect_tainted(handler)
    if not tainted:
        return
    for node in ast.walk(handler):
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


def _site_key(rel: str, fn: str, lineno: int) -> str:
    return f"{rel}::{fn}::{lineno}"


def _baseline_sites() -> set[str]:
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    # Accept either a list of site keys or the old count map during transition.
    if isinstance(data, list):
        return set(data)
    if isinstance(data, dict) and data and all(isinstance(v, int) for v in data.values()):
        raise AssertionError(
            "tests/raw_exception_helper_baseline.json still uses count-per-function "
            "keys. Regenerate as a sorted list of path::fn::lineno site keys."
        )
    return set(data)


def _current_sites(leaks) -> set[str]:
    return {_site_key(rel, fn, lineno) for rel, fn, lineno in leaks}


def test_no_new_raw_exception_text_in_helper_returns():
    baseline = _baseline_sites()
    leaks = find_helper_leaks()
    current = _current_sites(leaks)
    new = sorted(current - baseline)
    assert not new, (
        "Helper returns raw exception text to its caller "
        "(which may reach the client):\n  "
        + "\n  ".join(new)
        + "\n"
        + FIX_HINT
    )


def test_helper_baseline_only_lists_sites_that_still_leak():
    baseline = _baseline_sites()
    current = _current_sites(find_helper_leaks())
    stale = sorted(baseline - current)
    assert not stale, (
        "These helper sites no longer leak. Delete their entries in "
        "tests/raw_exception_helper_baseline.json so the list keeps shrinking:\n  "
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


def test_guard_catches_nested_if_stored_then_returned():
    sample = '''
def helper():
    try:
        return load()
    except Exception as e:
        if True:
            msg = f"err: {e}"
            return {"error": msg}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for node in ast.walk(fn):
                if isinstance(node, ast.ExceptHandler):
                    leaks.extend(_leaks_in_handler(node))
    assert len(leaks) == 1
