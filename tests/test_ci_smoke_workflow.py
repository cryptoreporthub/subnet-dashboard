"""Guard: ci-smoke.yml PR trigger and permissions match issue #1624 PR 0."""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci-smoke.yml"


def test_ci_smoke_pytest_includes_named_file():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "tests/test_learning_metrics_cold_fallback.py" in text
    assert "tests/test_scenario_memory_get_readonly.py" in text
    assert "tests/test_scenario_backfill_tick_and_precedence.py" in text
    assert "tests/test_scenario_ownership_invariants.py" in text
    smoke_runs = [step.get("run", "") for step in _load()["jobs"]["smoke"]["steps"]]
    live_words = {
        word
        for run in smoke_runs
        if "pytest" in run
        for line in run.splitlines()
        if not line.lstrip().startswith("#")
        for word in line.split()
    }
    assert "tests/test_issue_1654_resolver_status.py" in live_words
    assert "tests/test_issue_1655_calibration_guard.py" in live_words


def _load():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(wf):
    return wf.get("on", wf.get(True))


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
