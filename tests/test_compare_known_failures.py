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


def _count(path: Path, n: int) -> Path:
    path.write_text(f"{n}\n", encoding="utf-8")
    return path


def _nodeids(path: Path, ids: list[str]) -> Path:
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
    _count(tmp_path / "collected.count", 1)
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 1
    assert "NEW FAILURES (1)" in proc.stdout
    assert "tests.test_a::test_new" in proc.stdout


def test_new_failure_fails(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    known = _known(tmp_path / "known.txt", ["tests.test_b::test_old"])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 1
    assert "tests.test_a::test_new" in proc.stdout
    assert "full-suite failed" in summary
    assert "tests.test_a::test_new" in summary
    assert "full-suite blocked" in proc.stderr


def test_listed_failure_passes_the_job(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_old", "fail")])
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_old"])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 0
    assert "STILL FAILING" in proc.stdout
    assert "NEW FAILURES (0)" in proc.stdout
    assert "full-suite failed" not in summary


def test_fixed_test_warns_but_passes(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_old", "pass")])
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_old"])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 0
    assert "FIXED" in proc.stdout
    assert "warning" in proc.stderr.lower()
    assert "FIXED" in summary


def test_absent_listed_id_warns_but_passes(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_x", "test_other", "pass")])
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_missing"])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 0
    assert "ABSENT FROM REPORT" in proc.stdout
    assert "tests.test_a::test_missing" in proc.stdout
    assert "warning" in proc.stderr.lower()


def test_skipped_known_id_is_absent_with_warning(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_old", "skip")])
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_old"])
    _count(tmp_path / "collected.count", 1)
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 0
    assert "ABSENT FROM REPORT (1)" in proc.stdout
    assert "tests.test_a::test_old" in proc.stdout
    assert "warning" in proc.stderr.lower()


def test_blank_testcase_identity_fails(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" tests="1" failures="0" skipped="0" errors="0" time="1">'
        '<testcase classname="" name="" time="0.01"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 2
    assert "empty testcase identity" in (proc.stderr + summary)


def test_no_trusted_baseline_fails_closed(tmp_path):
    proc, summary = _run(
        tmp_path,
        ["--no-trusted-baseline", "f3618fc2ab2bb9095eac6e6be8d859584a03cf11"],
    )
    assert proc.returncode == 2
    assert "no trusted baseline on the base commit" in summary
    assert "full-suite blocked" in proc.stderr


def test_list_additions_oserror_emits_summary(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_ok", "pass")])
    base = _known(tmp_path / "base_known.txt", ["tests.test_a::test_old"])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(base),
            "--pr-known",
            str(tmp_path / "missing_pr_known.txt"),
            "--base-known",
            str(base),
            "--expected-count-file",
            "collected.count",
        ],
    )
    assert proc.returncode == 2
    assert "could not read known-failures list" in summary
    assert "missing known-failures list" in (proc.stderr + summary)


def test_error_annotation_message_keeps_colons(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 1)
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 1
    assert "tests/test_a.py::test_new" in proc.stderr
    assert "%3A" not in proc.stderr


def test_missing_pytest_xml_fails_loudly(tmp_path):
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(tmp_path / "pytest.xml"), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 2
    assert "did not produce a complete report" in summary
    assert "full-suite blocked" in proc.stderr


def test_empty_pytest_xml_fails_loudly(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text("", encoding="utf-8")
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 1)
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 2


def test_zero_testcases_fails_loudly(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="0"/></testsuites>',
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 5)
    proc, _summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 2


def test_partial_report_fails_completeness(tmp_path):
    junit = _xml(
        tmp_path / "pytest.xml",
        [("tests.test_a", "test_one", "pass"), ("tests.test_a", "test_two", "pass")],
    )
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 5)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 2
    assert "incomplete JUnit report" in (proc.stderr + summary)


def test_duplicate_padded_partial_missing_collected_id_exits_2(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" tests="2" failures="1" errors="1" skipped="0" time="1">'
        '<testcase classname="tests.test_a" name="test_a" time="0.01">'
        '<failure message="boom">boom</failure></testcase>'
        '<testcase classname="tests.test_a" name="test_a" time="0.01">'
        '<error message="teardown">teardown</error></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_a"])
    _count(tmp_path / "collected.count", 2)
    _nodeids(
        tmp_path / "collected.ids",
        ["tests/test_a.py::test_a", "tests/test_b.py::test_b"],
    )
    proc, summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--expected-count-file",
            "collected.count",
            "--expected-ids-file",
            "collected.ids",
        ],
    )
    assert proc.returncode == 2
    assert "missing" in (proc.stderr + summary).lower()
    assert "test_b" in (proc.stderr + summary)


def test_duplicate_collected_id_manifest_partial_junit_exits_2(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" tests="2" failures="1" errors="1" skipped="0" time="1">'
        '<testcase classname="tests.test_a" name="test_a" time="0.01">'
        '<failure message="boom">boom</failure></testcase>'
        '<testcase classname="tests.test_a" name="test_a" time="0.01">'
        '<error message="teardown">teardown</error></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_a"])
    _count(tmp_path / "collected.count", 2)
    _nodeids(
        tmp_path / "collected.ids",
        ["tests/test_a.py::test_a", "tests/test_a.py::test_a"],
    )
    proc, summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--expected-count-file",
            "collected.count",
            "--expected-ids-file",
            "collected.ids",
        ],
    )
    assert proc.returncode == 2
    assert "duplicate collected node ID" in (proc.stderr + summary)


def test_duplicate_rows_known_still_failing_passes(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" tests="2" failures="1" errors="1" skipped="0" time="1">'
        '<testcase classname="tests.test_a" name="test_old" time="0.01">'
        '<failure message="boom">boom</failure></testcase>'
        '<testcase classname="tests.test_a" name="test_old" time="0.01">'
        '<error message="teardown">teardown</error></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", ["tests.test_a::test_old"])
    _count(tmp_path / "collected.count", 1)
    _nodeids(tmp_path / "collected.ids", ["tests/test_a.py::test_old"])
    proc, _summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--expected-count-file",
            "collected.count",
            "--expected-ids-file",
            "collected.ids",
        ],
    )
    assert proc.returncode == 0
    assert "STILL FAILING" in proc.stdout


def test_duplicate_rows_unlisted_failure_exits_1(tmp_path):
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" tests="2" failures="1" errors="1" skipped="0" time="1">'
        '<testcase classname="tests.test_a" name="test_new" time="0.01">'
        '<failure message="boom">boom</failure></testcase>'
        '<testcase classname="tests.test_a" name="test_new" time="0.01">'
        '<error message="teardown">teardown</error></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 1)
    _nodeids(tmp_path / "collected.ids", ["tests/test_a.py::test_new"])
    proc, _summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--expected-count-file",
            "collected.count",
            "--expected-ids-file",
            "collected.ids",
        ],
    )
    assert proc.returncode == 1
    assert "tests.test_a::test_new" in proc.stdout


def test_extra_testcase_for_same_id_still_reports_new_failure(tmp_path):
    """Call failure plus teardown error duplicates testcase count but not collection count."""
    junit = tmp_path / "pytest.xml"
    junit.write_text(
        '<?xml version="1.0" encoding="utf-8"?>'
        '<testsuites name="pytest tests">'
        '<testsuite name="pytest" tests="2" failures="1" errors="1" skipped="0" time="1">'
        '<testcase classname="tests.test_a" name="test_new" time="0.01">'
        '<failure message="boom">boom</failure></testcase>'
        '<testcase classname="tests.test_a" name="test_new" time="0.01">'
        '<error message="teardown">teardown</error></testcase>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        ["--junit", str(junit), "--known", str(known), "--expected-count-file", "collected.count"],
    )
    assert proc.returncode == 1
    assert "tests.test_a::test_new" in proc.stdout
    assert "incomplete JUnit report" not in (proc.stderr + summary)


def test_duplicate_id_fail_then_pass_counts_as_fail(tmp_path):
    cases = [
        ("tests.test_a", "test_dup", "fail"),
        ("tests.test_a", "test_dup", "pass"),
        ("tests.test_a", "test_other", "pass"),
    ]
    junit = _xml(tmp_path / "pytest.xml", cases)
    known = _known(tmp_path / "known.txt", [])
    _count(tmp_path / "collected.count", 2)
    _nodeids(
        tmp_path / "collected.ids",
        ["tests/test_a.py::test_dup", "tests/test_a.py::test_other"],
    )
    proc, _summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(known),
            "--expected-count-file",
            "collected.count",
            "--expected-ids-file",
            "collected.ids",
        ],
    )
    assert proc.returncode == 1
    assert "tests.test_a::test_dup" in proc.stdout


def test_pr_adding_known_ids_fails(tmp_path):
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_ok", "pass")])
    base = _known(tmp_path / "base_known.txt", ["tests.test_a::test_old"])
    pr = _known(tmp_path / "pr_known.txt", ["tests.test_a::test_old", "tests.test_z::test_extra"])
    _count(tmp_path / "collected.count", 1)
    proc, summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(base),
            "--pr-known",
            str(pr),
            "--base-known",
            str(base),
            "--expected-count-file",
            "collected.count",
        ],
    )
    assert proc.returncode == 1
    assert "tests.test_z::test_extra" in proc.stdout
    assert "gained ids" in summary


def test_gate_uses_base_known_not_pr_tamper(tmp_path):
    """Classify against base list even if PR known file would forgive a failure."""
    junit = _xml(tmp_path / "pytest.xml", [("tests.test_a", "test_new", "fail")])
    base = _known(tmp_path / "base_known.txt", [])
    pr = _known(tmp_path / "pr_known.txt", ["tests.test_a::test_new"])
    _count(tmp_path / "collected.count", 1)
    proc, _summary = _run(
        tmp_path,
        [
            "--junit",
            str(junit),
            "--known",
            str(base),
            "--pr-known",
            str(pr),
            "--base-known",
            str(base),
            "--expected-count-file",
            "collected.count",
        ],
    )
    assert proc.returncode == 1
    assert "NEW FAILURES (1)" in proc.stdout


def _junit_id_to_nodeid(tid: str) -> str:
    import importlib.util

    spec = importlib.util.spec_from_file_location("compare_known_failures", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.junit_id_to_nodeid(tid)


def test_class_nodeid_for_single_segment_module():
    assert _junit_id_to_nodeid("tests.test_a::test_bar") == "tests/test_a.py::test_bar"


def test_class_nodeid_for_test_class():
    assert (
        _junit_id_to_nodeid("tests.test_a.TestFoo::test_bar")
        == "tests/test_a.py::TestFoo::test_bar"
    )


def test_class_nodeid_empty_classname_passthrough():
    assert _junit_id_to_nodeid("collection_error") == "collection_error"


def test_gate_setup_error_fails_closed(tmp_path):
    proc, summary = _run(
        tmp_path,
        ["--gate-setup-error", "PR head is missing tests/known_failures.txt"],
    )
    assert proc.returncode == 2
    assert "trusted baseline setup did not complete" in summary
    assert "full-suite blocked" in proc.stderr


def test_repo_known_failures_file_invariants():
    path = REPO / "tests" / "known_failures.txt"
    lines = [
        ln.strip()
        for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    assert lines, "known_failures.txt must list at least one id"
    assert len(lines) == len(set(lines)), "duplicate ids in known_failures.txt"
    assert lines == sorted(lines), "known_failures.txt should stay sorted"
