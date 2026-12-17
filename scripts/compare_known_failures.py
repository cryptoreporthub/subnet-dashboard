#!/usr/bin/env python3
"""Compare a pytest JUnit report to tests/known_failures.txt.

Prints plain-words blocking reasons first, then NEW FAILURES / FIXED / ABSENT /
STILL FAILING. Writes the same text to $GITHUB_STEP_SUMMARY when set.

Exit 2 if the JUnit file is missing, empty, unreadable, incomplete vs expected
collection count, or has no testcases.
Exit 1 if any failing test is not on the known list, or the PR added IDs to the list.
Exit 0 otherwise. FIXED and ABSENT listed tests never fail the job.
"""

from __future__ import annotations

import argparse
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def _case_id(case: ET.Element) -> str:
    name = case.get("name") or ""
    cls = case.get("classname") or ""
    return f"{cls}::{name}" if cls else name


def _outcome(case: ET.Element) -> str:
    if case.find("failure") is not None or case.find("error") is not None:
        return "fail"
    if case.find("skipped") is not None:
        return "skip"
    return "pass"


def _parse_junit_root(path: Path) -> ET.Element:
    if not path.is_file():
        raise FileNotFoundError(f"missing JUnit file: {path}")
    if path.stat().st_size == 0:
        raise ValueError(f"empty JUnit file: {path}")
    try:
        return ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc


def count_testcases(root: ET.Element) -> int:
    return sum(1 for _ in root.iter("testcase"))


def load_outcomes(path: Path) -> dict[str, str]:
    root = _parse_junit_root(path)
    outcomes: dict[str, str] = {}
    for case in root.iter("testcase"):
        tid = _case_id(case)
        if not tid:
            raise ValueError("empty testcase identity in JUnit report")
        state = _outcome(case)
        prev = outcomes.get(tid)
        if prev == "fail" or state == "fail":
            outcomes[tid] = "fail"
        elif prev is None:
            outcomes[tid] = state
    if not outcomes:
        raise ValueError(f"no <testcase> in {path}")
    return outcomes


def load_known(path: Path) -> set[str]:
    if not path.is_file():
        raise FileNotFoundError(f"missing known-failures list: {path}")
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            ids.add(text)
    return ids


def read_expected_count(path: Path) -> int:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"empty expected count file: {path}")
    try:
        value = int(text)
    except ValueError as exc:
        raise ValueError(f"invalid expected count in {path}: {text!r}") from exc
    if value < 1:
        raise ValueError(f"expected count must be positive, got {value}")
    return value


def load_expected_nodeids(path: Path) -> set[str]:
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if text and not text.startswith("#"):
            if text in ids:
                raise ValueError(f"duplicate collected node ID in {path}: {text!r}")
            ids.add(text)
    if not ids:
        raise ValueError(f"empty collected node ID list: {path}")
    return ids


def junit_report_nodeids(root: ET.Element) -> set[str]:
    present: set[str] = set()
    for case in root.iter("testcase"):
        tid = _case_id(case)
        if not tid:
            continue
        present.add(junit_id_to_nodeid(tid))
    return present


def assert_report_complete(root: ET.Element, expected: int) -> None:
    actual = count_testcases(root)
    if actual < expected:
        raise ValueError(
            f"incomplete JUnit report: {actual} testcase(s) in report, "
            f"pytest collected {expected}"
        )


def assert_collected_ids_present(root: ET.Element, collected: set[str]) -> None:
    present = junit_report_nodeids(root)
    missing = sorted(collected - present)
    if missing:
        sample = ", ".join(missing[:5])
        extra = f" (+{len(missing) - 5} more)" if len(missing) > 5 else ""
        raise ValueError(
            f"incomplete JUnit report: {len(missing)} collected test(s) missing "
            f"from report, e.g. {sample}{extra}"
        )


def junit_id_to_nodeid(tid: str) -> str:
    cls, sep, name = tid.partition("::")
    if not sep:
        return tid
    parts = cls.split(".")
    module_parts: list[str] = []
    class_parts: list[str] = []
    seen_class = False
    for part in parts:
        if seen_class or part.startswith("Test"):
            seen_class = True
            class_parts.append(part)
            continue
        module_parts.append(part)
    rel = "/".join(module_parts) + ".py" if module_parts else cls
    return "::".join([rel, *class_parts, name])


def classify(
    outcomes: dict[str, str], known: set[str]
) -> tuple[list[str], list[str], list[str], list[str]]:
    failed = {tid for tid, state in outcomes.items() if state == "fail"}
    passed = {tid for tid, state in outcomes.items() if state == "pass"}
    new_failures = sorted(failed - known)
    still_failing = sorted(failed & known)
    fixed = sorted(tid for tid in known if tid in passed)
    absent = sorted(
        tid
        for tid in known
        if tid not in outcomes or outcomes.get(tid) == "skip"
    )
    return new_failures, fixed, still_failing, absent


def list_additions(pr_known: Path, base_known: Path) -> list[str]:
    pr_ids = load_known(pr_known)
    base_ids = load_known(base_known)
    return sorted(pr_ids - base_ids)


def format_report(
    new_failures: list[str],
    fixed: list[str],
    still_failing: list[str],
    absent: list[str],
) -> str:
    lines = [
        f"NEW FAILURES ({len(new_failures)})",
        *new_failures,
        "",
        f"FIXED ({len(fixed)})",
        *fixed,
    ]
    if fixed:
        lines.append(
            "Remove each FIXED id from tests/known_failures.txt when ready. "
            "A fixed test does not fail this job."
        )
    lines.extend(
        [
            "",
            f"ABSENT FROM REPORT ({len(absent)})",
            *absent,
        ]
    )
    if absent:
        lines.append(
            "Listed tests missing from the JUnit report are warnings only; "
            "remove stale ids when confirmed."
        )
    lines.extend(["", f"STILL FAILING ({len(still_failing)})", *still_failing])
    return "\n".join(lines).rstrip() + "\n"


def _github_escape_title(value: str) -> str:
    return (
        value.replace("%", "%25")
        .replace("\r", "%0D")
        .replace("\n", "%0A")
        .replace(":", "%3A")
        .replace(",", "%2C")
    )


def _github_escape_message(value: str) -> str:
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def emit_workflow_commands(kind: str, title: str, message: str) -> None:
    safe_title = _github_escape_title(title)
    safe_message = _github_escape_message(message)
    print(f"::{kind} title={safe_title}::{safe_message}", file=sys.stderr)


def _error_section_title(kind: str) -> str:
    if kind == "no_baseline":
        return "## full-suite failed: no trusted baseline on the base commit"
    if kind == "known_list":
        return "## full-suite failed: could not read known-failures list"
    if kind == "gate_setup":
        return "## full-suite failed: trusted baseline setup did not complete"
    return "## full-suite failed: the full suite did not produce a complete report"


def plain_words_header(
    *,
    new_failures: list[str],
    list_additions: list[str],
    report_error: str | None,
    report_error_kind: str = "junit",
) -> str:
    if report_error:
        return f"{_error_section_title(report_error_kind)}\n\n{report_error}\n"
    if list_additions:
        lines = [
            "## full-suite failed: tests/known_failures.txt gained ids versus base",
            "",
            f"{len(list_additions)} id(s) were added on this branch (not allowed):",
            *list_additions,
            "",
        ]
        return "\n".join(lines)
    if new_failures:
        n = len(new_failures)
        noun = "test" if n == 1 else "tests"
        lines = [
            f"## full-suite failed: {n} new failing {noun} blocked this check",
            "",
            "Each listed test failed and is not on the base known-failures list:",
            *new_failures,
            "",
            "There is no automatic rerun; fix the test or refresh the baseline on main in a separate change.",
            "",
        ]
        return "\n".join(lines)
    return ""


def announce_blockers(
    *,
    new_failures: list[str],
    list_additions: list[str],
    report_error: str | None,
    report_error_kind: str = "junit",
) -> None:
    if report_error:
        if report_error_kind == "no_baseline":
            message = report_error
        elif report_error_kind == "known_list":
            message = f"Could not read known-failures list: {report_error}"
        elif report_error_kind == "gate_setup":
            message = report_error
        else:
            message = f"The full suite did not produce a complete report: {report_error}"
        emit_workflow_commands("error", "full-suite blocked", message)
        return
    if list_additions:
        emit_workflow_commands(
            "error",
            "full-suite blocked",
            "tests/known_failures.txt must not grow on a PR: "
            + ", ".join(list_additions[:10])
            + (f" (+{len(list_additions) - 10} more)" if len(list_additions) > 10 else ""),
        )
        return
    for tid in new_failures[:10]:
        node = junit_id_to_nodeid(tid)
        emit_workflow_commands(
            "error",
            "full-suite blocked",
            f"New failing test: {node} (not on base known_failures.txt)",
        )
    if len(new_failures) > 10:
        emit_workflow_commands(
            "error",
            "full-suite blocked",
            f"{len(new_failures) - 10} more new failing tests; see job summary for the full list.",
        )


def warn_fixed_and_absent(fixed: list[str], absent: list[str]) -> None:
    for tid in fixed:
        emit_workflow_commands(
            "warning",
            "full-suite fixed known failure",
            f"Known failure now passes: {junit_id_to_nodeid(tid)} — consider removing from tests/known_failures.txt",
        )
    for tid in absent:
        emit_workflow_commands(
            "warning",
            "full-suite absent known failure",
            f"Listed known failure missing from JUnit report: {junit_id_to_nodeid(tid)}",
        )


def _write_summary(text: str) -> None:
    dest = os.environ.get("GITHUB_STEP_SUMMARY")
    if not dest:
        return
    with open(dest, "a", encoding="utf-8") as handle:
        handle.write(text if text.endswith("\n") else text + "\n")


def _emit_report_error(
    report_error: str, *, quiet: bool, report_error_kind: str = "junit"
) -> int:
    print(f"compare_known_failures FAILED: {report_error}", file=sys.stderr)
    header = plain_words_header(
        new_failures=[],
        list_additions=[],
        report_error=report_error,
        report_error_kind=report_error_kind,
    )
    if not quiet:
        if header:
            _write_summary(header)
        announce_blockers(
            new_failures=[],
            list_additions=[],
            report_error=report_error,
            report_error_kind=report_error_kind,
        )
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", default="pytest.xml")
    parser.add_argument(
        "--known",
        default="tests/known_failures.txt",
        help="Known-failure ids for comparison (use base commit file on PRs).",
    )
    parser.add_argument(
        "--pr-known",
        default="",
        help="PR tests/known_failures.txt path; compared to --base-known when set.",
    )
    parser.add_argument(
        "--base-known",
        default="",
        help="Base branch tests/known_failures.txt; fail if --pr-known adds ids.",
    )
    parser.add_argument(
        "--expected-count",
        type=int,
        default=0,
        help="Number of tests pytest collected (must match JUnit testcase count).",
    )
    parser.add_argument(
        "--expected-count-file",
        default="",
        help="File containing the collected test count from pytest --collect-only.",
    )
    parser.add_argument(
        "--expected-ids-file",
        default="",
        help="File of pytest node IDs from --collect-only (one per line).",
    )
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--no-trusted-baseline",
        default="",
        metavar="BASE_SHA",
        help="Fail closed: base has no tests/known_failures.txt blob to trust.",
    )
    parser.add_argument(
        "--gate-setup-error",
        default="",
        metavar="MESSAGE",
        help="Fail closed: trusted baseline step did not finish successfully.",
    )
    args = parser.parse_args(argv)

    if args.no_trusted_baseline:
        return _emit_report_error(
            f"No trusted baseline on base {args.no_trusted_baseline}: "
            "tests/known_failures.txt is missing at the base commit.",
            quiet=args.quiet,
            report_error_kind="no_baseline",
        )

    if args.gate_setup_error:
        return _emit_report_error(
            args.gate_setup_error,
            quiet=args.quiet,
            report_error_kind="gate_setup",
        )

    report_error: str | None = None
    try:
        junit_path = Path(args.junit)
        root = _parse_junit_root(junit_path)
        expected = args.expected_count
        if args.expected_count_file:
            expected = read_expected_count(Path(args.expected_count_file))
        if expected:
            assert_report_complete(root, expected)
        if args.expected_ids_file:
            collected_ids = load_expected_nodeids(Path(args.expected_ids_file))
            assert_collected_ids_present(root, collected_ids)
        outcomes = load_outcomes(junit_path)
        known = load_known(Path(args.known))
    except FileNotFoundError as exc:
        msg = str(exc)
        kind = "known_list" if "known-failures" in msg else "junit"
        return _emit_report_error(msg, quiet=args.quiet, report_error_kind=kind)
    except (OSError, ValueError) as exc:
        return _emit_report_error(str(exc), quiet=args.quiet, report_error_kind="junit")

    added_ids: list[str] = []
    if args.pr_known and args.base_known:
        try:
            added_ids = list_additions(Path(args.pr_known), Path(args.base_known))
        except (OSError, ValueError) as exc:
            return _emit_report_error(
                str(exc), quiet=args.quiet, report_error_kind="known_list"
            )

    new_failures, fixed, still_failing, absent = classify(outcomes, known)
    header = plain_words_header(
        new_failures=new_failures,
        list_additions=added_ids,
        report_error=None,
    )
    body = format_report(new_failures, fixed, still_failing, absent)
    combined = (header + "\n" + body) if header else body
    if not args.quiet:
        sys.stdout.write(combined)
        _write_summary(combined)
        warn_fixed_and_absent(fixed, absent)
    block = bool(new_failures) or bool(added_ids)
    if block and not args.quiet:
        announce_blockers(
            new_failures=new_failures,
            list_additions=added_ids,
            report_error=None,
        )
    if added_ids or new_failures:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
