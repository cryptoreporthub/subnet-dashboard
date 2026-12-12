"""CI guard: GET route handlers must not call known write/stamp/trigger helpers.

Past mistakes:
- #1652 / 7eee8169: GET /api/scenario-memory called
  backfill_scenario_outcomes_from_predictions() and wrote scenario_memory.json
- #1634 / #1656: GET resolver entry points triggered resolve work

Behavior tests already cover some paths. This AST denylist fails when a GET
handler gains a new call to a known mutator, with an error that names the fix.

ponytail: ceiling: body-local Call names only (no 1-hop helpers, no aliased
callables, no api_route GET). Upgrade: runtime spy or 1-hop call graph.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = ("internal", "server.py", "asgi_entry.py")
GET_METHODS = {"get"}

# Names that have caused real GET-side-effect bugs. Grow this list when a new
# class of GET write is fixed by hand — do not put every save_* here until
# audited (many GETs still refresh caches on purpose).
FORBIDDEN_CALLS = {
    "backfill_scenario_outcomes_from_predictions",
    "resolve_due_predictions",
    "run_once",  # scheduler.run_once — live resolver trigger on POST paths
    "fire_weights",
    "save_predictions",
    "safe_write_json",
}

FIX_HINT = (
    "Move the write to a POST (with write-auth) or a background job. "
    "GET handlers must stay read-only for these mutators: "
    + ", ".join(sorted(FORBIDDEN_CALLS))
)

# Floor equals the measured GET-handler count at land time so dropping a
# SCAN_ROOTS entry (e.g. server.py) cannot silently pass.
MIN_GET_HANDLERS = 164


def _is_get_route(fn: ast.AST) -> bool:
    for dec in getattr(fn, "decorator_list", []):
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
            if dec.func.attr in GET_METHODS:
                return True
    return False


def _call_name(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def count_get_handlers(root: Path = REPO_ROOT) -> int:
    files = []
    for entry in SCAN_ROOTS:
        path = root / entry
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(sorted(path.rglob("*.py")))
    n = 0
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and _is_get_route(fn):
                n += 1
    return n


def find_get_mutations(root: Path = REPO_ROOT):
    """Return [(relpath, function, lineno, call_name)] for forbidden GET calls."""
    files = []
    for entry in SCAN_ROOTS:
        path = root / entry
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(sorted(path.rglob("*.py")))
    hits = []
    for path in files:
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        rel = path.relative_to(root).as_posix()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not _is_get_route(fn):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call):
                    name = _call_name(node)
                    if name in FORBIDDEN_CALLS:
                        hits.append((rel, fn.name, node.lineno, name))
    return hits


def test_get_routes_do_not_call_forbidden_mutators():
    handlers = count_get_handlers()
    assert handlers >= MIN_GET_HANDLERS, (
        f"GET-handler scan found only {handlers} handlers under {SCAN_ROOTS}; "
        f"expected at least {MIN_GET_HANDLERS}. A broken SCAN_ROOTS must not pass."
    )
    hits = find_get_mutations()
    assert not hits, (
        "GET route calls a known write/stamp/trigger helper:\n  "
        + "\n  ".join(
            f"{rel}:{lineno} in {fn}() calls {name}()"
            for rel, fn, lineno, name in hits
        )
        + "\n"
        + FIX_HINT
    )


def test_guard_would_catch_pre_7eee8169_scenario_memory_get(tmp_path):
    """Reproduce the #1652 GET stamper that 7eee8169 removed via find_get_mutations."""
    sample = '''
from fastapi import APIRouter
learning_router = APIRouter()

@learning_router.get("/api/scenario-memory")
async def api_scenario_memory():
    from internal.learning.scenario_outcomes import backfill_scenario_outcomes_from_predictions
    backfill_scenario_outcomes_from_predictions()
    return {"status": "ok"}
'''
    weed = tmp_path / "internal" / "weed.py"
    weed.parent.mkdir(parents=True)
    weed.write_text(sample)
    hits = find_get_mutations(tmp_path)
    assert hits == [
        (
            "internal/weed.py",
            "api_scenario_memory",
            8,
            "backfill_scenario_outcomes_from_predictions",
        )
    ]
