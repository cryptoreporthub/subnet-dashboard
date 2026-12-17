"""Behavior of scripts/compare_known_failures.py against pytest JUnit XML."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "compare_known_failures.py"


def _xml(path: Path, cases: list[tuple[str, str, str]]) -> Path:
    rows = []
    fails = 0
    skips = 0
    for cls, name, outcome in cases:
        body = ""
        if outcome == "fail":
            body = '<failure message="boom">boom</failure>'
            fails += 1
        elif outcome == "error":
            body = '<error message="boom">boom</error>'
            fails += 1
        elif outcome == "skip":
            body = '<skipped message="skip"/>'
            skips += 1
        rows.append(
            f'<testcase classname="{cls}" name="{name}" time="0.01">{body}</testcase>'
        )
    path.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<testsuites name="pytest tests">'
        f'<testsuite name="pytest" errors="0" failures="{fails}" skipped="{skips}" '
        f'tests="{len(cases)}" time="1">{"".join(rows)}</testsuite></testsuites>',
        encoding="utf-8",
    )
    return path


def _known(path: Path, ids: list[str]) -> Path:
    path.write_text("\n".join(ids) + ("\n" if ids else ""), encoding="utf-8")
    return path


def _run(tmp_path: Path, args: list[str], env_extra: dict[str, str] | None = None):
    env = dict(**{k: v for k, v in os.environ.items()})
    summary = tmp_path / "summary.md"
    env["GITHUB_STEP_SUMMARY"] = str(summary)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return proc, summary.read_text(encoding="utf-8") if summary.exists() else ""


def test_error_child_is_a_new_failure(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "error")])
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(tmp_path, ["--junit", str(junit), "--known", str(known)])
    assert proc.returncode == 1
    assert "NEW FAILURES (1)" in proc.stdout
    assert "tests.test_a::test_new" in proc.stdout


def test_new_failure_fails(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    known = _known(tmp_path / "known.txt", ["tests.test_b::test_old"])
    proc, summary = _run(tmp_path, ["--junit", str(junit), "--known", str(known)])
    assert proc.returncode == 1
    assert "tests.test_a::test_new" in proc.stdout
    assert "NEW FAILURES" in proc.stdout
    assert "tests.test_a::test_new" in summary


def test_listed_failure_passes_the_job(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_old", "fail")])
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_old"])
    proc, summary = _run(tmp_path, ["--junit", str(junit), "--known", str(known)])
    assert proc.returncode == 0
    assert "tests.test_a::test_old" in proc.stdout
    assert "STILL FAILING" in proc.stdout
    assert "NEW FAILURES (0)" in proc.stdout
    assert "tests.test_a::test_old" in summary


def test_fixed_test_passes_with_remove_note(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_old", "pass")])
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_old"])
    proc, summary = _run(tmp_path, ["--junit", str(junit), "--known", str(known)])
    assert proc.returncode == 0
    assert "tests.test_a::test_old" in proc.stdout
    assert "FIXED" in proc.stdout
    assert "remove" in proc.stdout.lower()
    assert "tests/known_failures.txt" in proc.stdout
    assert "remove" in summary.lower()


def test_flaky_test_that_passes_on_rerun_passes(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_flake", "fail")])
    rerun = _xml(tmp_path / "pytest-rerun.xml", [("tests.test_a", "test_flake", "pass")])
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--rerun", str(rerun)],
    )
    assert proc.returncode == 0
    assert "NEW FAILURES (0)" in proc.stdout


def test_missing_pytest_xml_fails_loudly(tmp_path):
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(tmp_path / "pytest.xml"), "--known", str(known)],
    )
    assert proc.returncode == 2
    assert proc.returncode != 0
    err = proc.stdout + proc.stderr
    assert "pytest.xml" in err
    assert "NEW FAILURES (0)" not in proc.stdout


def test_empty_pytest_xml_fails_loudly(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text("", encoding="utf-8")
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(tmp_path, ["--junit", str(junit), "--known", str(known)])
    assert proc.returncode == 2
    err = proc.stdout + proc.stderr
    assert "empty" in err.lower() or "cannot read" in err.lower() or "no <testcase>" in err.lower()


def test_zero_testcases_fails_loudly(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="0"/></testsuites>',
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(tmp_path, ["--junit", str(junit), "--known", str(known)])
    assert proc.returncode == 2
    err = proc.stdout + proc.stderr
    assert "no <testcase>" in err.lower() or "0 test" in err.lower()


def test_rerun_still_failing_fails(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    rerun = _xml(tmp_path / "pytest-rerun.xml", [("tests.test_a", "test_new", "fail")])
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--rerun", str(rerun)],
    )
    assert proc.returncode == 1
    assert "tests.test_a::test_new" in proc.stdout
    assert "NEW FAILURES (1)" in proc.stdout


def test_rerun_skip_does_not_clear_new_failure(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    rerun = _xml(tmp_path / "pytest-rerun.xml", [("tests.test_a", "test_new", "skip")])
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--rerun", str(rerun)],
    )
    assert proc.returncode == 1
    assert "NEW FAILURES (1)" in proc.stdout


def test_missing_rerun_xml_keeps_new_failure(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    known = _known(tmp_path / "known.txt", [])
    proc, _summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--rerun",
            str(tmp_path / "pytest-rerun.xml"),
        ],
    )
    assert proc.returncode == 1
    assert "NEW FAILURES (1)" in proc.stdout
    assert "rerun XML ignored" in proc.stderr


def test_class_nodeid_for_rerun_list(tmp_path):
    junit = _xml(
        tmp_path / "pytest.xml",
        [("tests.test_a.TestFoo", "test_bar", "fail")],
    )
    known = _known(tmp_path / "known.txt", [])
    out = tmp_path / "new_nodeids.txt"
    proc, _summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--write-new-nodeids",
            str(out),
            "--no-fail-on-new",
            "--quiet",
        ],
    )
    assert proc.returncode == 0
    assert out.read_text(encoding="utf-8").strip() == "tests/test_a.py::TestFoo::test_bar"


def test_write_new_nodeids_does_not_fail_when_no_fail_on_new(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    known = _known(tmp_path / "known.txt", [])
    out = tmp_path / "new_nodeids.txt"
    proc, _summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--write-new-nodeids",
            str(out),
            "--no-fail-on-new",
            "--quiet",
        ],
    )
    assert proc.returncode == 0
    assert out.read_text(encoding="utf-8").strip() == "tests/test_a.py::test_new"
