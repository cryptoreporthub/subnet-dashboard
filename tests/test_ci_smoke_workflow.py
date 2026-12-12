"""Guard: ci-smoke.yml PR trigger/permissions + smoke pytest list sync."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "ci-smoke.yml"
SMOKE_SCRIPT = ROOT / "scripts" / "ci_smoke_pytest.sh"
SMOKE_STEP = "Endpoint contract + server + learning loop tests"

# Named pins: scenario/learning modules plus historically forgotten files
# (0174c69b pick_scheduler, d5f1e2e2 soul_map_io) and this sync test itself.
REQUIRED_SMOKE_MODULES = (
    "tests/test_ci_smoke_workflow.py",
    "tests/test_learning_metrics_cold_fallback.py",
    "tests/test_scenario_memory_get_readonly.py",
    "tests/test_scenario_backfill_tick_and_precedence.py",
    "tests/test_scenario_ownership_invariants.py",
    "tests/test_pick_scheduler.py",
    "tests/test_soul_map_io.py",
)

_MODULE = re.compile(r"tests/test_[\w]+\.py")


def _load():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(wf):
    return wf.get("on", wf.get(True))


def _smoke_step_run() -> str:
    steps = _load()["jobs"]["smoke"]["steps"]
    step = next(s for s in steps if s.get("name") == SMOKE_STEP)
    return step["run"]


def _script_text() -> str:
    return SMOKE_SCRIPT.read_text(encoding="utf-8")


def _pytest_block(script_text: str) -> str:
    lines = script_text.splitlines()
    starts = [i for i, line in enumerate(lines) if re.search(r"\bpython -m pytest\b", line)]
    assert starts, "no python -m pytest command in scripts/ci_smoke_pytest.sh"
    assert len(starts) == 1, "more than one python -m pytest command in scripts/ci_smoke_pytest.sh"
    block: list[str] = []
    for i in range(starts[0], len(lines)):
        block.append(lines[i])
        if "tee ci-test-output.txt" in lines[i]:
            break
    else:
        raise AssertionError("pytest command must tee to ci-test-output.txt")
    return "\n".join(block)


def _listed_modules(script_text: str | None = None) -> list[str]:
    block = _pytest_block(script_text if script_text is not None else _script_text())
    # Bash ignores text after #; do not treat commented-out paths as listed.
    stripped = "\n".join(line.split("#", 1)[0] for line in block.splitlines())
    modules = _MODULE.findall(stripped)
    assert modules, "no tests/test_*.py paths in the smoke pytest command"
    assert len(modules) == len(set(modules)), "a test path is listed twice in scripts/ci_smoke_pytest.sh"
    return modules


def test_ci_smoke_pull_request_has_no_branches_filter():
    pr = _triggers(_load())["pull_request"]
    assert "branches" not in pr


def test_ci_smoke_pull_request_types():
    types = _triggers(_load())["pull_request"]["types"]
    assert set(types) == {"opened", "synchronize", "reopened", "edited"}


def test_ci_smoke_workflow_permissions():
    perms = _load()["permissions"]
    assert perms["contents"] == "read"
    assert perms["actions"] == "read"
    assert perms["checks"] == "write"


def test_smoke_pytest_step_calls_script_not_inline_list():
    run = _smoke_step_run()
    assert "scripts/ci_smoke_pytest.sh" in run
    assert "tests/test_" not in run, (
        "smoke pytest module list must live in scripts/ci_smoke_pytest.sh, not ci-smoke.yml"
    )


def test_ci_smoke_pytest_includes_named_file():
    text = _script_text()
    listed = set(_listed_modules(text))
    for module in REQUIRED_SMOKE_MODULES:
        assert module in listed, (
            f"{module} missing from smoke list; add it to scripts/ci_smoke_pytest.sh"
        )


def test_commented_out_required_pin_is_not_listed():
    pin = "tests/test_pick_scheduler.py"
    broken = _script_text().replace(f"  {pin} \\", f"  # {pin} \\", 1)
    assert broken != _script_text()
    listed = set(_listed_modules(broken))
    assert pin not in listed
    for module in REQUIRED_SMOKE_MODULES:
        if module == pin:
            continue
        assert module in listed


def test_every_listed_smoke_module_exists():
    missing = [m for m in _listed_modules() if not (ROOT / m).is_file()]
    assert missing == [], f"smoke list paths do not exist: {missing}"
