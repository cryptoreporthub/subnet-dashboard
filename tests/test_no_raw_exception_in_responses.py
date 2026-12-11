"""CI guard: HTTP route handlers must not send raw exception text to clients.

Exception messages can hold file paths, SQL, upstream URLs or secrets. This
leak was fixed by hand in #1663, #1665 and #1667 (cad08183) and kept coming
back, so this test now fails when a route adds a new one.

What counts as a leak: inside a function decorated as a FastAPI route
(@app.get, @router.post, @x.api_route ...), an "except ... as e" block whose
return value, JSONResponse(...)/HTTPException(...) call, or raise uses e
(str(e), f"{e}", repr(e), e ...).

Fix: log with logger.exception(...) and return
internal.api_errors.public_error("<code>") (or fixed user-facing copy).

Routes that already leaked when this guard landed are listed in
tests/raw_exception_response_baseline.json. The list may only shrink:
fixing one means lowering or deleting its entry, and a new leak fails with
its file and line.
"""

from __future__ import annotations

import ast
import json
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = REPO_ROOT / "tests" / "raw_exception_response_baseline.json"
SCAN_ROOTS = ("internal", "server.py", "asgi_entry.py")
ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "api_route", "websocket"}
RESPONSE_CALLS = {
    "JSONResponse",
    "HTTPException",
    "PlainTextResponse",
    "HTMLResponse",
    "Response",
    "ORJSONResponse",
}

FIX_HINT = (
    "Log the exception with logger.exception(...) and return "
    "internal.api_errors.public_error('<code>') instead of the exception text."
)


def _is_route(fn: ast.AST) -> bool:
    for dec in getattr(fn, "decorator_list", []):
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
            if dec.func.attr in ROUTE_METHODS:
                return True
    return False


def _uses(node: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(node))


def _call_name(call: ast.Call) -> str:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return ""


def _leaks_in_handler(handler: ast.ExceptHandler):
    name = handler.name
    if not name:
        return
    for stmt in handler.body:
        for node in ast.walk(stmt):
            if isinstance(node, ast.Return) and node.value is not None:
                if _uses(node.value, name):
                    yield node.lineno
            elif isinstance(node, ast.Raise) and node.exc is not None:
                # "raise e" / "raise X from e" keep the text server-side.
                if not isinstance(node.exc, ast.Name) and _uses(node.exc, name):
                    yield node.lineno
            elif isinstance(node, ast.Call) and _call_name(node) in RESPONSE_CALLS:
                if _uses(node, name):
                    yield node.lineno


def find_leaks(root: Path = REPO_ROOT):
    """Return [(relpath, function, lineno)] for every raw-exception leak."""
    files = []
    for entry in SCAN_ROOTS:
        p = root / entry
        if p.is_file():
            files.append(p)
        elif p.is_dir():
            files.extend(sorted(p.rglob("*.py")))
    leaks = []
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        rel = path.relative_to(root).as_posix()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _is_route(fn):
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


def test_no_new_raw_exception_text_in_route_responses():
    baseline = _baseline()
    leaks = find_leaks()
    current = _count(leaks)
    new = sorted(
        {
            f"{rel}:{lineno} in {fn}()"
            for rel, fn, lineno in leaks
            if current[f"{rel}::{fn}"] > baseline.get(f"{rel}::{fn}", 0)
        }
    )
    assert not new, (
        "Route handler sends raw exception text to the client:\n  "
        + "\n  ".join(new)
        + "\n"
        + FIX_HINT
    )


def test_baseline_only_lists_routes_that_still_leak():
    baseline = _baseline()
    current = _count(find_leaks())
    stale = sorted(k for k, n in baseline.items() if current.get(k, 0) < n)
    assert not stale, (
        "These routes no longer leak (or leak less). Lower or delete their entries in "
        "tests/raw_exception_response_baseline.json so the list keeps shrinking:\n  "
        + "\n  ".join(stale)
    )
