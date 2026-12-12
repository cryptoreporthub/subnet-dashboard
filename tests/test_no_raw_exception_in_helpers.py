"""CI guard: helpers must not embed raw exception text in returned values.

Route handlers are covered by PR #1699. This catches the gap that keeps
coming back: non-route helpers (cockpit builders, summarizers) that put
`str(exc)` / f"{exc}" into a return value, including when the text is
stored in a local first (even inside nested if/for/with), mutated into a
container, or produced via traceback.format_exc / sys.exc_info.

Fixed by hand in #1663 (cockpit section builders) and #1665 (panel
summarizers). This test fails when a helper adds a new one.

Fix: log with logger.exception(...) and return fixed user-facing copy
(or public_error for API-shaped dicts). Do not interpolate the exception.

Policy: bans raw exception *text* (and returning the exception object).
Returning metadata such as type(exc).__name__ is allowed.

Sites that already leaked when this guard landed are listed in
tests/raw_exception_helper_baseline.json as
path::fn::<sha1 of stripped return line>::<ordinal among twins>.
Line shifts above a site do not churn the key; editing the return line
does. The list may only shrink.
"""

from __future__ import annotations

import ast
import hashlib
import json
from collections import defaultdict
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
TEXT_BUILTINS = frozenset({"str", "repr", "ascii", "format"})
CONTAINER_MUTATORS = frozenset(
    {"append", "extend", "insert", "update", "setdefault", "add"}
)
EXC_TEXT_CALLS = frozenset(
    {
        "format_exc",
        "format_exception",
        "format_exception_only",
        "print_exc",
        "print_exception",
    }
)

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


def _uses_any(node: ast.AST, names: set[str]) -> bool:
    return any(_uses(node, n) for n in names)


def _base_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return _base_name(node.value)
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return None


def _parents(tree: ast.AST) -> dict[int, ast.AST]:
    out: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            out[id(child)] = parent
    return out


def _is_exc_text_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name) and func.id in EXC_TEXT_CALLS:
        return True
    if isinstance(func, ast.Attribute) and func.attr in EXC_TEXT_CALLS:
        return True
    if isinstance(func, ast.Name) and func.id == "exc_info":
        return True
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "exc_info"
        and isinstance(func.value, ast.Name)
        and func.value.id == "sys"
    ):
        return True
    return False


def _has_exc_text_call(value: ast.AST) -> bool:
    return any(_is_exc_text_call(n) for n in ast.walk(value))


def _is_metadata_use(name_node: ast.Name, parents: dict[int, ast.AST]) -> bool:
    """type(exc) / type(exc).__name__ / exc.__class__ / exc.__class__.__name__."""
    parent = parents.get(id(name_node))
    if parent is None:
        return False
    if (
        isinstance(parent, ast.Call)
        and isinstance(parent.func, ast.Name)
        and parent.func.id == "type"
        and len(parent.args) == 1
        and parent.args[0] is name_node
    ):
        return True
    if (
        isinstance(parent, ast.Attribute)
        and parent.attr == "__class__"
        and parent.value is name_node
    ):
        return True
    return False


_TEXT_ATTRS = frozenset(
    {
        "args",
        "msg",
        "message",
        "strerror",
        "filename",
        "__str__",
        "__repr__",
        "__format__",
        "__traceback__",
    }
)


def _is_attribute_metadata(name_node: ast.Name, parents: dict[int, ast.AST]) -> bool:
    """exc.errno-style attribute reads (not text attrs) are metadata."""
    parent = parents.get(id(name_node))
    if not isinstance(parent, ast.Attribute) or parent.value is not name_node:
        return False
    return parent.attr not in _TEXT_ATTRS


def _expr_extracts_text(
    value: ast.AST, exc_names: set[str], parents: dict[int, ast.AST]
) -> bool:
    """True if value produces raw exception text."""
    if _has_exc_text_call(value):
        return True
    if not exc_names or not _uses_any(value, exc_names):
        return False
    for node in ast.walk(value):
        if isinstance(node, ast.JoinedStr) and _uses_any(node, exc_names):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in TEXT_BUILTINS:
                if any(_uses_any(a, exc_names) for a in node.args):
                    return True
            if isinstance(func, ast.Attribute) and func.attr in TEXT_BUILTINS:
                if any(_uses_any(a, exc_names) for a in node.args):
                    return True
        if isinstance(node, ast.Attribute) and node.attr in _TEXT_ATTRS:
            if isinstance(node.value, ast.Name) and node.value.id in exc_names:
                return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in {"__str__", "__repr__", "__format__"}:
                if isinstance(node.func.value, ast.Name) and node.func.value.id in exc_names:
                    return True
        if isinstance(node, ast.Name) and node.id in exc_names:
            if _is_metadata_use(node, parents) or _is_attribute_metadata(node, parents):
                continue
            parent = parents.get(id(node))
            if parent is value or isinstance(
                parent, (ast.Return, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.keyword)
            ):
                return True
            if isinstance(parent, ast.Call) and not (
                isinstance(parent.func, ast.Name) and parent.func.id == "type"
            ):
                return True
            if isinstance(parent, ast.BinOp):
                return True
    return False


def _assign_targets_and_value(node: ast.AST):
    if isinstance(node, ast.Assign):
        return node.targets, node.value
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return [node.target], node.value
    if isinstance(node, ast.AugAssign):
        return [node.target], node.value
    if isinstance(node, ast.NamedExpr):
        return [node.target], node.value
    return [], None


def _collect_tainted(handler: ast.ExceptHandler) -> set[str]:
    """Names that hold the exception object or raw text derived from it."""
    parents = _parents(handler)
    exc_names: set[str] = {handler.name} if handler.name else set()
    text_names: set[str] = set()
    changed = True
    while changed:
        changed = False
        for node in ast.walk(handler):
            targets, value = _assign_targets_and_value(node)
            if value is not None:
                value_is_text = _expr_extracts_text(
                    value, exc_names, parents
                ) or _uses_any(value, text_names)
                value_is_exc = (
                    isinstance(value, ast.Name)
                    and value.id in exc_names
                    and not value_is_text
                )
                for target in targets:
                    if isinstance(target, ast.Name):
                        if value_is_exc and target.id not in exc_names:
                            exc_names.add(target.id)
                            changed = True
                        if value_is_text and target.id not in text_names:
                            text_names.add(target.id)
                            changed = True
                    else:
                        base = _base_name(target)
                        if base and value_is_text and base not in text_names:
                            text_names.add(base)
                            changed = True

            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr not in CONTAINER_MUTATORS:
                    continue
                base = _base_name(node.func.value)
                if not base:
                    continue
                args = list(node.args) + [kw.value for kw in node.keywords if kw.value]
                if any(
                    _expr_extracts_text(a, exc_names, parents) or _uses_any(a, text_names)
                    for a in args
                ):
                    if base not in text_names:
                        text_names.add(base)
                        changed = True
    return exc_names | text_names


def _exc_aliases(handler: ast.ExceptHandler) -> set[str]:
    if not handler.name:
        return set()
    names = {handler.name}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(handler):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Name):
                if node.value.id in names:
                    for t in node.targets:
                        if isinstance(t, ast.Name) and t.id not in names:
                            names.add(t.id)
                            changed = True
            elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Name):
                if (
                    node.value.id in names
                    and isinstance(node.target, ast.Name)
                    and node.target.id not in names
                ):
                    names.add(node.target.id)
                    changed = True
    return names


def _return_leaks(value: ast.AST, tainted: set[str], handler: ast.ExceptHandler) -> bool:
    parents = _parents(handler)
    exc_names = _exc_aliases(handler)
    text_names = tainted - exc_names

    if _uses_any(value, text_names):
        return True
    if _expr_extracts_text(value, exc_names, parents):
        return True
    return False


def _leaks_in_handler(handler: ast.ExceptHandler):
    tainted = _collect_tainted(handler)
    for node in ast.walk(handler):
        if isinstance(node, ast.Return) and node.value is not None:
            if _return_leaks(node.value, tainted, handler):
                yield node.lineno


def _iter_direct_handlers(fn: ast.AST):
    """ExceptHandlers in fn, skipping nested functions/classes."""
    stack = list(reversed(list(getattr(fn, "body", []))))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.ExceptHandler):
            yield node
        stack.extend(reversed(list(ast.iter_child_nodes(node))))


def _fingerprint(line: str) -> str:
    normalized = " ".join(line.strip().split())
    return hashlib.sha1(
        normalized.encode("utf-8"), usedforsecurity=False
    ).hexdigest()[:12]


def find_helper_leaks(root: Path = REPO_ROOT):
    """Return [(relpath, function, lineno, fingerprint)] for helper return leaks."""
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
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        source_lines = source.splitlines()
        rel = path.relative_to(root).as_posix()
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if _is_route(fn):
                continue
            lines = set()
            for handler in _iter_direct_handlers(fn):
                lines.update(_leaks_in_handler(handler))
            for lineno in sorted(lines):
                line = (
                    source_lines[lineno - 1]
                    if 0 < lineno <= len(source_lines)
                    else ""
                )
                leaks.append((rel, fn.name, lineno, _fingerprint(line)))
    return leaks


def _site_key(rel: str, fn: str, fingerprint: str, ordinal: int = 0) -> str:
    # Ordinal disambiguates identical return lines in the same function.
    return f"{rel}::{fn}::{fingerprint}::{ordinal}"


def _baseline_sites() -> set[str]:
    data = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return set(data)
    if isinstance(data, dict) and data and all(isinstance(v, int) for v in data.values()):
        raise AssertionError(
            "tests/raw_exception_helper_baseline.json still uses count-per-function "
            "keys. Regenerate as path::fn::<fingerprint>::<ordinal> site keys."
        )
    return set(data)


def _current_sites(leaks) -> set[str]:
    """Build stable keys: fingerprint of the return line + ordinal among twins."""
    by_fn: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for rel, fn, lineno, fp in leaks:
        by_fn[(rel, fn)].append((lineno, fp))
    sites: set[str] = set()
    for (rel, fn), items in by_fn.items():
        items.sort()
        seen: dict[str, int] = defaultdict(int)
        for _lineno, fp in items:
            ordinal = seen[fp]
            seen[fp] += 1
            sites.add(_site_key(rel, fn, fp, ordinal))
    return sites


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
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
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
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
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
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_guard_catches_dict_mutation_then_return():
    sample = '''
def helper():
    try:
        return load()
    except Exception as e:
        result = {}
        result["message"] = str(e)
        return result
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_guard_catches_list_append_then_return():
    sample = '''
def helper():
    try:
        return load()
    except Exception as e:
        result = []
        result.append(str(e))
        return result
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_guard_allows_exception_type_name_metadata():
    sample = '''
def helper():
    try:
        return load()
    except Exception as exc:
        return {"error_type": type(exc).__name__}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert leaks == []


def test_guard_catches_format_exc_without_as():
    sample = '''
def helper():
    try:
        return load()
    except Exception:
        return {"error": traceback.format_exc()}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_guard_catches_augassign_then_return():
    sample = '''
def helper():
    try:
        return load()
    except Exception as e:
        m = "x: "
        m += str(e)
        return m
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_guard_catches_stored_format_exc_without_as():
    sample = '''
def helper():
    try:
        return load()
    except Exception:
        m = traceback.format_exc()
        return {"err": m}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_guard_catches_imported_format_exc_name():
    sample = '''
def helper():
    try:
        return load()
    except Exception:
        return {"err": format_exc()}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_site_key_stable_across_line_shift():
    """Adding a blank line above a leak must not change the baseline key."""
    before = "def h():\n    try:\n        return 1\n    except Exception as e:\n        return str(e)\n"
    after = "def h():\n\n    try:\n        return 1\n    except Exception as e:\n        return str(e)\n"
    fp_before = _fingerprint(before.splitlines()[4])
    fp_after = _fingerprint(after.splitlines()[5])
    assert fp_before == fp_after
    assert _site_key("x.py", "h", fp_before) == _site_key("x.py", "h", fp_after)


def test_guard_catches_dunder_str():
    sample = '''
def helper():
    try:
        return load()
    except Exception as e:
        return {"error": e.__str__()}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1


def test_guard_catches_walrus_stored_then_returned():
    sample = '''
def helper():
    try:
        return load()
    except Exception as e:
        if (msg := str(e)):
            return {"error": msg}
'''
    tree = ast.parse(sample)
    leaks = []
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef):
            for handler in _iter_direct_handlers(fn):
                leaks.extend(_leaks_in_handler(handler))
    assert len(leaks) == 1
