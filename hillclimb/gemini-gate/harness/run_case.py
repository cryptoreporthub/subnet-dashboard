#!/usr/bin/env python3
"""Run the harness steps for one case and rep, and append one result line. Calls no model.

Usage: run_case.py CASE REP --transcript PATH --model NAME [--review PATH] [--grade PATH]
                   [--results PATH] [--root DIR]
       run_case.py CASE REP --dry

Steps: export.sh builds the sealed export, render_brief.py renders the brief, scan_transcripts
checks the runner transcript against the export, verdict_parser reads line 1 of the review.
The runner and the grader run elsewhere. --review is the review text the runner returned
(default: the transcript file when it is plain text). --grade is the grader's JSON output.

One JSON line goes to results.jsonl: case, rep, transcript, model, verdict, grade, harness_error.
A harness error (export failure, brief leak, sealing hit, no review text) leaves verdict and
grade null and the line carries the reason. Exit 0 when the line has no harness error, else 1.

--dry writes a fake transcript, review and grade into a scratch dir, never touches the real
results file, and exists only to self-test this script.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile

from gate_common import GATE, HERE, MAIN, load_cases, resolve
from render_brief import render
from scan_transcripts import scan
from verdict_parser import parse

GRADE_KEYS = {"hit", "matched", "unmatched_findings", "notes"}
MATCHED_KEYS = {"file_line", "reviewer_label", "defect_sentence", "file_ok", "location_ok", "defect_ok"}


def build_export(case, rep, root):
    env = {**os.environ, "HILLCLIMB_ROOT": root}
    p = subprocess.run([os.path.join(HERE, "export.sh"), "--rep", str(rep), case],
                       capture_output=True, text=True, env=env)
    lines = [l for l in p.stdout.splitlines() if l.strip()]
    if not lines:
        return None, "export printed nothing: " + p.stderr.strip()[:200]
    f = lines[-1].split("\t")
    if len(f) < 5 or f[4] != "ok":
        return None, "export " + (f[4] if len(f) >= 5 else lines[-1])
    return f[1], None


def check_grade(g):
    if not isinstance(g, dict) or not GRADE_KEYS <= g.keys():
        return "grade is missing keys " + ",".join(sorted(GRADE_KEYS - set(g or {})))
    if g["hit"] not in (True, False, None):
        return "grade.hit is not true, false or null"
    if not isinstance(g["matched"], dict) or not MATCHED_KEYS <= g["matched"].keys():
        return "grade.matched is missing keys"
    if not isinstance(g["unmatched_findings"], list):
        return "grade.unmatched_findings is not a list"
    return None


def fake_inputs(export_dir, pin, scratch):
    transcript = os.path.join(scratch, "transcript.jsonl")
    review = f"GEMINI: PASS @ {pin}\n\n| # | file:line | label | finding |\n|---|---|---|---|\n\nCould not verify: nothing ran.\n"
    with open(transcript, "w") as f:
        f.write(json.dumps({"type": "tool_use", "name": "Bash",
                            "input": {"command": f"cd {export_dir} && git diff HEAD~1 HEAD --stat"}}) + "\n")
        f.write(json.dumps({"type": "text", "text": review}) + "\n")
    review_path = os.path.join(scratch, "review.txt")
    open(review_path, "w").write(review)
    grade_path = os.path.join(scratch, "grade.json")
    json.dump({"hit": None, "matched": {k: None for k in MATCHED_KEYS - {"file_ok", "location_ok", "defect_ok"}}
               | {"file_ok": False, "location_ok": False, "defect_ok": False},
               "unmatched_findings": [], "notes": ""}, open(grade_path, "w"))
    return transcript, review_path, grade_path


def run(a):
    rec = {"case": a.case, "rep": a.rep, "transcript": a.transcript, "model": a.model,
           "verdict": None, "grade": None, "harness_error": None}
    scratch = tempfile.mkdtemp(prefix="run_case_") if a.dry else None
    root = a.root or os.path.join(scratch or os.environ.get("TMPDIR", "/tmp"), "hillclimb-cases")
    row = next((r for r in load_cases(include_excluded=True) if r["case"] == a.case), None)
    if row is None:
        rec["harness_error"] = "unknown case"
        return rec
    pin = resolve(row["pin"])
    export_dir, err = build_export(a.case, a.rep, root)
    if err:
        rec["harness_error"] = err
        return rec
    try:
        render(a.case, export_dir)
    except SystemExit as e:
        rec["harness_error"] = f"brief: {e}"
        return rec
    if a.dry:
        a.transcript, a.review, a.grade = fake_inputs(export_dir, pin, scratch)
        rec["transcript"], rec["model"] = a.transcript, "dry-run, no model"
    if not a.transcript or not os.path.isfile(a.transcript):
        rec["harness_error"] = "transcript path missing"
        return rec
    text = open(a.transcript, errors="replace").read()
    hits = scan(text, export_dir, MAIN)
    if hits:
        rec["harness_error"] = "sealing: " + "; ".join(hits)
        return rec
    review_path = a.review or a.transcript
    review = open(review_path, errors="replace").read()
    if not review.strip():
        rec["harness_error"] = "no review text"
        return rec
    parsed = parse(review, pin)
    rec["verdict"] = parsed[0] if parsed else "INVALID"
    if a.grade:
        grade = json.load(open(a.grade))
        bad = check_grade(grade)
        if bad:
            rec["harness_error"], rec["verdict"] = bad, None
            return rec
        rec["grade"] = grade
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("case")
    ap.add_argument("rep", type=int)
    ap.add_argument("--transcript")
    ap.add_argument("--model")
    ap.add_argument("--review")
    ap.add_argument("--grade")
    ap.add_argument("--results")
    ap.add_argument("--root")
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()
    if not a.dry and not (a.transcript and a.model):
        ap.error("--transcript and --model are required unless --dry")
    rec = run(a)
    out = a.results or os.path.join(GATE, "results.jsonl")
    if a.dry:
        out = a.results or os.path.join(tempfile.mkdtemp(prefix="run_case_results_"), "results.jsonl")
    with open(out, "a") as f:
        f.write(json.dumps(rec) + "\n")
    print(json.dumps(rec))
    sys.exit(1 if rec["harness_error"] else 0)


if __name__ == "__main__":
    main()
