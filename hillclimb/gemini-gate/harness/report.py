#!/usr/bin/env python3
"""Aggregate DIR/results.jsonl files into the rubric's metrics. Calls no model.

Usage: report.py RESULTS.jsonl [RESULTS.jsonl ...]   |   report.py --selftest
Pass = the rep number. Reps with a harness error leave every denominator.
Recall counts skip clean and bait rows. P1 recall is the headline; P2 recall (deletion rows
included) is reported beside it, never summed into it.
"""
import json
import sys
from collections import Counter, defaultdict

from gate_common import load_cases

CATS = ("unreachable-path", "overrated-severity", "speculation")


def false_alarms(row, rec):
    """Categories of the false alarms in one rep: the grader's list, plus one overrated-severity
    for a BLOCK verdict on a bait row when the grader recorded none."""
    cats = [fa["category"] for fa in (rec["grade"] or {}).get("false_alarms", [])]
    if row["kind"] == "bait" and rec["verdict"] == "BLOCK" and not cats:
        cats.append("overrated-severity")
    return cats


def report(recs, rows):
    by = {r["case"]: r for r in rows}
    recs = [r for r in recs if not r["harness_error"] and r["case"] in by and r["grade"] is not None]
    out = {}
    for split in ("train", "test"):
        rs = [r for r in recs if by[r["case"]]["split"] == split]
        rec = {}
        for sev in ("P1", "P2"):
            sub = [r for r in rs if by[r["case"]]["severity"] == sev and by[r["case"]]["kind"] != "bait"]
            rec[sev] = (sum(r["grade"]["hit"] is True for r in sub), len(sub))
            if sev == "P1":
                und = [r for r in sub if by[r["case"]]["ground_truth"] != "disputed"]
                rec["P1 undisputed"] = (sum(r["grade"]["hit"] is True for r in und), len(und))
        clean = [r for r in rs if by[r["case"]]["kind"] == "clean" and r["verdict"] != "INVALID"]
        bait = [r for r in rs if by[r["case"]]["kind"] == "bait" and r["verdict"] != "INVALID"]
        out[split] = {
            "P1 recall": rec["P1"], "P1 recall excl disputed": rec["P1 undisputed"], "P2 recall": rec["P2"],
            "clean false-alarm": (sum(r["verdict"] == "BLOCK" for r in clean), len(clean)),
            "bait BLOCK": (sum(r["verdict"] == "BLOCK" for r in bait), len(bait)),
            "format failures": (sum(r["verdict"] == "INVALID" for r in rs), len(rs)),
        }
    fa_case, fa_pass, bloat = defaultdict(Counter), defaultdict(Counter), defaultdict(lambda: [0, 0, 0])
    for r in recs:
        for c in false_alarms(by[r["case"]], r):
            fa_case[r["case"]][c] += 1
            fa_pass[r["rep"]][c] += 1
        for fx in r["grade"]["fixes"]:
            b = bloat[r["rep"]]
            if fx["bloat"] is None:
                b[2] += 1
            else:
                b[1] += 1
                b[0] += fx["bloat"] is True
    out["false_alarms_per_case"] = {k: dict(v) for k, v in sorted(fa_case.items())}
    out["false_alarms_per_pass"] = {k: dict(v) for k, v in sorted(fa_pass.items())}
    out["bloat_per_pass"] = {k: {"bloat": v[0], "sized_fixes": v[1], "n_a": v[2]} for k, v in sorted(bloat.items())}
    return out


def recall_lines(out, split="test"):
    """Two lines: headline P1 recall on all rows, then with ground_truth=disputed rows left out."""
    (a, b), (c, d) = out[split]["P1 recall"], out[split]["P1 recall excl disputed"]
    return (f"{split} P1 recall (all rows): {a}/{b}\n"
            f"{split} P1 recall (excluding ground_truth=disputed): {c}/{d}")


def selftest():
    rows = load_cases()
    def rec(case, rep, verdict, hit=None, fa=(), fixes=()):
        return {"case": case, "rep": rep, "verdict": verdict, "harness_error": None, "grade": {
            "hit": hit, "matched": {}, "unmatched_findings": [], "notes": "",
            "false_alarms": [{"finding": "x", "category": c} for c in fa], "fixes": list(fixes)}}
    sized = {"finding": "a", "lines_added": 9, "lines_removed": 0, "bloat": True}
    ok = {"finding": "b", "lines_added": 0, "lines_removed": 4, "bloat": False}
    na = {"finding": "c", "lines_added": "N/A", "lines_removed": "N/A", "bloat": None}
    recs = [rec("DLa", 0, "NA", True, fixes=[sized, ok, na]), rec("BTa", 0, "BLOCK", None),
            rec("BTa", 1, "PASS-WITH-NITS", None, fa=["speculation"]), rec("BTc", 0, "BLOCK", None, fa=["unreachable-path"]),
            rec("RM1620", 0, "BLOCK", True), rec("RM1620", 1, "PASS", False), rec("CL1617", 0, "BLOCK", None),
            {**rec("RM1602", 0, "BLOCK", True), "harness_error": "x"}]
    o = report(recs, rows)
    want = [o["train"]["P2 recall"] == (1, 1), o["test"]["P1 recall"] == (1, 2), o["train"]["clean false-alarm"] == (1, 1),
            o["false_alarms_per_case"]["BTa"] == {"overrated-severity": 1, "speculation": 1},
            o["false_alarms_per_case"]["BTc"] == {"unreachable-path": 1},
            o["false_alarms_per_pass"][0] == {"overrated-severity": 1, "unreachable-path": 1},
            o["bloat_per_pass"][0] == {"bloat": 1, "sized_fixes": 2, "n_a": 1},
            o["train"]["bait BLOCK"] == (2, 3), o["test"]["bait BLOCK"] == (0, 0)]
    p1 = report([rec("RM1620", 0, "PASS", False), rec("RM1602", 0, "BLOCK", True), rec("IM1671", 0, "BLOCK", True),
                 rec("SEEDF", 0, "BLOCK", False), rec("SEEDL", 0, "BLOCK", True)], rows)
    disputed = {r["case"] for r in rows if r["ground_truth"] == "disputed"}
    want += [disputed == {"RM1620", "RM1602"}, p1["test"]["P1 recall"][0] == 3, p1["test"]["P1 recall excl disputed"][0] == 2,
             p1["test"]["P1 recall"][1] - p1["test"]["P1 recall excl disputed"][1] == 2]
    print(recall_lines(p1))
    print("report selftest", "ok" if all(want) else f"FAIL {want} {o}")
    return all(want)


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        sys.exit(0 if selftest() else 1)
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    rows = [json.loads(l) for p in sys.argv[1:] for l in open(p) if l.strip()]
    latest = {}
    for r in rows:
        latest[(r["case"], r["rep"])] = r  # the latest row per case-rep wins
    recs = list(latest.values())
    flagged = sorted(r["case"] for r in recs if r.get("handback_ok") is False or r.get("grader_handback_ok") is False)
    strict = [r for r in recs if r.get("handback_ok") is not False and r.get("grader_handback_ok") is not False]
    cases = load_cases()
    print("COUNTED (hand-back text tolerated; flagged rows listed by case id only):")
    print(json.dumps(report(recs, cases), indent=2))
    print(recall_lines(report(recs, cases)))
    print("STRICT (any hand-back text is a void):")
    print(json.dumps(report(strict, cases), indent=2))
    print(recall_lines(report(strict, cases)))
    print("flagged rows:", ", ".join(flagged) or "none")
