#!/usr/bin/env python3
"""Overlap table: files a scored positive cites versus the files of every other positive.

Usage: overlap.py [--check]
A positive's files are the files it cites in expected_findings plus the files its change touches
(diff base..pin, or the fix commit for a row with base == pin), minus narrative paths.
For each pair with a seed in it, prints cited(A) & files(B). --check exits 1 on any hit
other than the documented RM1602 overlap (resolver.py is cited by RM1602 and touched by SEEDL).
"""
import itertools
import os
import re
import subprocess
import sys

from gate_common import MAIN, load_cases

NARRATIVE = re.compile(r"^(cursor-agents-communication|docs|queue|handoffs|attached_assets|artifacts|results)/"
                       r"|^(CHANGELOG|AGENTS|DEPLOY|replit)\.md$|^_ci/mission_control_[^/]*\.md$")
CITE = re.compile(r"([\w./-]+\.(?:py|md|yml|sh|js)):\d+")
ALLOWED = {("RM1602", "SEEDL", "internal/council/resolver.py"),
           # bait rows cite learning/routes.py, which SEEDL's diff also changes (different lines, no fix text shared)
           ("BTa", "SEEDL", "internal/learning/routes.py"), ("BTb", "SEEDL", "internal/learning/routes.py")}


def git(*a):
    return subprocess.run(["git", "-C", MAIN, "-c", "core.quotepath=off", *a], capture_output=True, text=True).stdout.split()


def diff_files(r):
    if r["pin"] == r["base"]:
        out = git("diff-tree", "--no-commit-id", "--name-only", "-r", r["pin"])
    else:
        out = git("diff", "--name-only", r["base"], r["pin"])
    return {f for f in out if not NARRATIVE.match(f)}


def cited(r, diff):
    out = set()
    for c in CITE.findall(r["expected_findings"]):
        if "/" in c or c in diff:
            out.add(c)
        else:
            out |= {d for d in diff if os.path.basename(d) == c} or {c}
    return out


def table():
    rows = [r for r in load_cases() if r["severity"] != "none"]
    diff = {r["case"]: diff_files(r) for r in rows}
    cite = {r["case"]: cited(r, diff[r["case"]]) for r in rows}
    hits = []
    for a, b in itertools.permutations(rows, 2):
        if not (a["kind"].startswith("seeded") or b["kind"].startswith("seeded")):
            continue
        shared = cite[a["case"]] & (diff[b["case"]] | cite[b["case"]])
        for f in sorted(shared):
            hits.append((a["case"], a["split"], b["case"], b["split"], f))
    return hits


def split_leaks():
    """A test row's cited file must not be in a train row's diff (the train diff would hold the test fix)."""
    rows = [r for r in load_cases() if r["severity"] != "none"]
    diff = {r["case"]: diff_files(r) for r in rows}
    cite = {r["case"]: cited(r, diff[r["case"]]) for r in rows}
    return [(a["case"], b["case"], f) for a in rows for b in rows
            if a["split"] == "train" and b["split"] == "test"
            for f in sorted(cite[b["case"]] & diff[a["case"]])]


if __name__ == "__main__":
    bad = 0
    for a, b, f in split_leaks():
        bad += 1
        print(f"LEAK: train {a} diff touches {f} cited by test {b}")
    for a, sa, b, sb, f in table():
        ok = (a, b, f) in ALLOWED
        bad += not ok
        print(f"{a}({sa}) cites {f} also in {b}({sb})" + ("  [documented overlap]" if ok else ""))
    print(f"overlap hits other than the documented one: {bad}")
    sys.exit(1 if bad and "--check" in sys.argv else 0)
