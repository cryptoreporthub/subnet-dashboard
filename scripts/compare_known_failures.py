#!/usr/bin/env python3
"""Compare a pytest JUnit report to tests/known_failures.txt.

Prints NEW FAILURES, FIXED, and STILL FAILING. Writes the same text to
$GITHUB_STEP_SUMMARY when that env var is set.

Exit 2 if the JUnit file is missing, empty, unreadable, or has no testcases.
Exit 1 if any failing test is not on the known list (after --rerun overlay).
Exit 0 otherwise. FIXED tests never fail the job.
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


def load_outcomes(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise FileNotFoundError(f"missing JUnit file: {path}")
    if path.stat().st_size == 0:
        raise ValueError(f"empty JUnit file: {path}")
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    outcomes: dict[str, str] = {}
    for case in root.iter("testcase"):
        outcomes[_case_id(case)] = _outcome(case)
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


def classify(outcomes: dict[str, str], known: set[str]) -> tuple[list[str], list[str], list[str]]:
    failed = {tid for tid, state in outcomes.items() if state == "fail"}
    passed = {tid for tid, state in outcomes.items() if state == "pass"}
    new_failures = sorted(failed - known)
    still_failing = sorted(failed & known)
    fixed = sorted(tid for tid in known if tid in passed)
    return new_failures, fixed, still_failing


def format_report(new_failures: list[str], fixed: list[str], still_failing: list[str]) -> str:
    lines = [
        f"NEW FAILURES ({len(new_failures)})",
        *new_failures,
        "",
        f"FIXED ({len(fixed)})",
        *fixed,
    ]
    if fixed:
        lines.append(
            "Remove each FIXED id from tests/known_failures.txt. "
            "A fixed test does not fail this job."
        )
    lines.extend(["", f"STILL FAILING ({len(still_failing)})", *still_failing])
    return "\n".join(lines).rstrip() + "\n"


def overlay(base: dict[str, str], rerun: dict[str, str]) -> dict[str, str]:
    merged = dict(base)
    for tid, state in rerun.items():
        if state == "skip" and base.get(tid) == "fail":
            continue
        merged[tid] = state
    return merged


def _write_summary(text: str) -> None:
    dest = os.environ.get("GITHUB_STEP_SUMMARY")
    if not dest:
        return
    with open(dest, "a", encoding="utf-8") as handle:
        handle.write(text if text.endswith("\n") else text + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junit", default="pytest.xml")
    parser.add_argument("--known", default="tests/known_failures.txt")
    parser.add_argument("--rerun", default="")
    parser.add_argument("--write-new-nodeids", default="")
    parser.add_argument("--no-fail-on-new", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    try:
        outcomes = load_outcomes(Path(args.junit))
        known = load_known(Path(args.known))
    except (OSError, ValueError) as exc:
        print(f"compare_known_failures FAILED: {exc}", file=sys.stderr)
        return 2
    if args.rerun:
        try:
            outcomes = overlay(outcomes, load_outcomes(Path(args.rerun)))
        except (OSError, ValueError) as exc:
            print(f"compare_known_failures: rerun XML ignored ({exc})", file=sys.stderr)
    new_failures, fixed, still_failing = classify(outcomes, known)
    if args.write_new_nodeids:
        Path(args.write_new_nodeids).write_text(
            "".join(junit_id_to_nodeid(tid) + "\n" for tid in new_failures),
            encoding="utf-8",
        )
    text = format_report(new_failures, fixed, still_failing)
    if not args.quiet:
        sys.stdout.write(text)
        _write_summary(text)
    if new_failures and not args.no_fail_on_new:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
