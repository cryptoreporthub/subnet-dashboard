"""The homepage hydration step must not treat a timed-out failure as a pass."""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

WORKFLOW = (
    Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci-smoke.yml"
)


def _hydration_script() -> str:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["smoke"]["steps"]
    step = next(
        item for item in steps if item.get("name") == "Homepage hydration smoke"
    )
    return step["run"]


def _run(output: str, code: int) -> int:
    script = _hydration_script()
    wrapper = (
        "timeout() {\n"
        "  cat <<'END_OF_SYNTHETIC'\n"
        f"{output}\n"
        "END_OF_SYNTHETIC\n"
        f"  return {code}\n"
        "}\n"
        f"{script}"
    )
    proc = subprocess.run(["bash", "-c", wrapper], capture_output=True, text=True)
    return proc.returncode


def test_exit_124_with_only_passes_is_a_pass():
    assert _run("2 passed, 1 warning in 3.10s", 124) == 0


def test_exit_124_with_zero_passed_is_not_a_pass():
    assert _run("0 passed in 0.01s", 124) == 124
    assert _run("10 passed in 0.01s", 124) == 0


def test_exit_124_with_failed_and_passed_is_not_a_pass():
    assert _run("1 failed, 2 passed in 3.10s", 124) == 124


def test_exit_124_with_error_or_collection_failure_is_not_a_pass():
    assert _run("2 passed\n1 error", 124) == 124
    assert (
        _run("2 passed\nERROR collecting tests/test_homepage_hydration_smoke.py", 124)
        == 124
    )
    assert (
        _run("2 passed\nFAILED tests/test_homepage_hydration_smoke.py::test_root", 124)
        == 124
    )


def test_real_pytest_exit_codes_are_preserved():
    assert _run("2 passed", 0) == 0
    assert _run("1 failed, 2 passed", 1) == 1
    assert _run("", 124) == 124
