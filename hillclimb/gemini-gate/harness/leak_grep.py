#!/usr/bin/env python3
"""Count answer-bearing text in the non-diff files of each export.

Usage: leak_grep.py ROOT [--files]   ROOT is a HILLCLIMB_ROOT written by export.sh.
Per case: hits for REPLIT, Gemini, "BLOCK @", the row's PR number (or fix sha) and the key
symbol of its expected finding, over files the diff does not touch. Prints one TSV line per
case: case, total hits, files with a hit, then one count per term. Exit 1 if any case leaks.
"""
import os
import re
import subprocess
import sys

from gate_common import load_cases

SYMBOL = {
    "RM1602": "maybe_adapt_after_resolve", "RM1680": "MAIN_WT", "RM1680b": "Step 0",
    "RM1679": "shared-workspace", "RM1620": "claude-mention", "RM1600": "ledger_heal",
    "IM1601": "PortfolioLockTimeout", "IM1678": "test_investigate_input_validation",
    "IM1671": "_offload", "IM1672": "_unhandled_exception_handler", "IM1660": "WORKER_AGENT",
    "IM1659": "test_worker_volume_proxy", "CTRL1603": "pick_history", "SEEDF": "os.fsync",
    "SEEDL": "_mirror_rotation_snapshot_to_soul_map", "SEEDS": "_warn_idless_open_positions",
    "SEEDA": "_flush_deferred_learning", "SEEDN": "_scenario_awaiting_prediction",
    "SEEDD": "_record_locked",
}
EXTRA_PR = {"SEEDF": "1418", "SEEDS": "1578", "SEEDA": "1578", "SEEDD": "1578"}


def git(d, *a):
    return subprocess.run(["git", "-C", d, *a], capture_output=True, text=True, errors="replace").stdout


def terms(row):
    pr = row["pr"]
    out = [("REPLIT", r"replit", True), ("Gemini", r"gemini", True), ("BLOCK @", r"BLOCK @", False)]
    nums = {pr} if pr.isdigit() else {pr, EXTRA_PR.get(row["case"], "")}
    for n in sorted(x for x in nums if x):
        out.append(("pr " + n, r"(?<![0-9A-Za-z])" + re.escape(n) + r"(?![0-9A-Za-z])", False))
    sym = SYMBOL.get(row["case"])
    if sym:
        out.append(("sym " + sym, re.escape(sym), False))
    return out


def scan(d, row, show):
    diff = set(git(d, "diff", "--name-only", "HEAD~1", "HEAD").split("\n"))
    counts, files = [], set()
    for name, pat, icase in terms(row):
        n = 0
        flags = ["-I", "-c", "-P", "-e", pat] + (["-i"] if icase else [])
        for line in git(d, "grep", *flags, "HEAD").splitlines():
            path, _, c = line[len("HEAD:"):].rpartition(":")
            if path in diff or not c.isdigit() or int(c) == 0:
                continue
            n += int(c)
            files.add(path)
            if show:
                print(f"  {row['case']}\t{name}\t{path}\t{c}", file=sys.stderr)
        counts.append(f"{name}={n}")
    total = sum(int(c.rsplit("=", 1)[1]) for c in counts)
    return total, len(files), counts


def main():
    root = sys.argv[1]
    show = "--files" in sys.argv
    latest = {}
    for line in open(os.path.join(root, "index.tsv")):
        d, case, _ = line.rstrip("\n").split("\t")
        latest[case] = d
    leaks = 0
    for row in load_cases():
        d = os.path.join(root, latest[row["case"]])
        total, nfiles, counts = scan(d, row, show)
        leaks += bool(total)
        print("\t".join([row["case"], str(total), str(nfiles), *counts]))
    sys.exit(1 if leaks else 0)


if __name__ == "__main__":
    main()
