#!/usr/bin/env python3
"""Ingest one case and rep from files, and append one result line. Calls no model.

Usage: run_case.py --run NAME --case ID --rep K --transcript PATH [--ingest] [--root DIR]
       run_case.py --dry CASE REP        (self-test on a real export, fake files)
       run_case.py --selftest            (synthetic fixture, no real case)

File protocol. The export dir (export.sh --rep K ID) is found by name, never rebuilt here. The runner
wrote <export>/REVIEW.md; render_grader.py wrote <export>/GRADER.md; the grader wrote
<export>/GRADE.json. This script reads REVIEW.md (line 1 is the verdict), scans the runner
transcript with scan_transcripts, copies it with cp to NAME/traces/<case>_rep<K>.jsonl, and with
--ingest also reads GRADE.json (needs false_alarms and fixes) and records it. The model id is read from the
transcript (message.model), never passed in.

NAME is the run directory (smoke/ or baseline/, relative to hillclimb/gemini-gate, or absolute).
One JSON line goes to NAME/results.jsonl: case, rep, transcript, model, verdict, grade, harness_error.
A harness error (missing file, brief leak, sealing hit, bad grade) leaves the line with the reason.
Exit 0 when the line has no harness error, else 1.

Output. A train row prints its result line. A test row prints only counts over NAME/results.jsonl:
cases, pass, fail, errors. Pass is hit true, or hit null with a verdict other than BLOCK. Review text,
grade text and per-case outcomes are never printed for a test row.
"""
import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile

from gate_common import GATE, HERE, MAIN, export_path, load_cases, resolve
from render_brief import render
from scan_transcripts import scan
from verdict_parser import parse

GRADE_KEYS = {"hit", "matched", "unmatched_findings", "false_alarms", "fixes", "notes"}
FA_CATEGORIES = {"unreachable-path", "overrated-severity", "speculation"}
FIX_KEYS = {"finding", "lines_added", "lines_removed", "bloat"}
MATCHED_KEYS = {"file_line", "reviewer_label", "defect_sentence", "file_ok", "location_ok", "defect_ok"}


def transcript_models(text):
    """Distinct model ids named in a JSONL transcript (message.model or a top-level model key)."""
    found = []
    for line in text.splitlines():
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if not isinstance(doc, dict):
            continue
        msg = doc.get("message") if isinstance(doc.get("message"), dict) else doc
        m = msg.get("model")
        if isinstance(m, str) and m and m not in found:
            found.append(m)
    return found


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
    if not isinstance(g["false_alarms"], list):
        return "grade.false_alarms is not a list"
    for fa in g["false_alarms"]:
        if not isinstance(fa, dict) or set(fa) != {"finding", "category"} or fa["category"] not in FA_CATEGORIES:
            return "grade.false_alarms entry needs finding and a category of " + "|".join(sorted(FA_CATEGORIES))
    if not isinstance(g["fixes"], list):
        return "grade.fixes is not a list"
    for fx in g["fixes"]:
        if not isinstance(fx, dict) or not FIX_KEYS <= fx.keys():
            return "grade.fixes entry is missing keys"
        sized = all(isinstance(fx[k], int) and not isinstance(fx[k], bool) and fx[k] >= 0
                    for k in ("lines_added", "lines_removed"))
        na = fx["lines_added"] == "N/A" and fx["lines_removed"] == "N/A" and fx["bloat"] is None
        if not (sized and fx["bloat"] in (True, False)) and not na:
            return "grade.fixes entry must be two counts and a bool bloat, or N/A, N/A and null (never 0 for unknown)"
    return None


def fake_inputs(export_dir, pin, scratch):
    """Write a fake transcript, REVIEW.md and GRADE.json; return the transcript path."""
    transcript = os.path.join(scratch, "transcript.jsonl")
    review = f"GEMINI: PASS @ {pin}\n\n| # | file:line | label | finding |\n|---|---|---|---|\n\nCould not verify: nothing ran.\n"
    with open(transcript, "w") as f:
        f.write(json.dumps({"type": "tool_use", "name": "Bash",
                            "input": {"command": f"cd {export_dir} && git diff HEAD~1 HEAD --stat"}}) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"model": "dry-run-no-model", "content": "done"}}) + "\n")
    open(os.path.join(export_dir, "REVIEW.md"), "w").write(review)
    json.dump({"hit": None, "matched": {k: None for k in MATCHED_KEYS - {"file_ok", "location_ok", "defect_ok"}}
               | {"file_ok": False, "location_ok": False, "defect_ok": False},
               "unmatched_findings": [], "false_alarms": [], "fixes": [], "notes": ""},
              open(os.path.join(export_dir, "GRADE.json"), "w"))
    return transcript


def ingest(row, rep, export_dir, run_dir, transcript, with_grade):
    """Read the files, scan and copy the transcript, return the result record."""
    case = row["case"]
    rec = {"case": case, "rep": rep, "transcript": None, "model": None,
           "verdict": None, "grade": None, "harness_error": None}
    pin = resolve(row["pin"]) or row["pin"]
    review_path = os.path.join(export_dir, "REVIEW.md")
    if not os.path.isfile(review_path):
        rec["harness_error"] = "REVIEW.md missing in the export"
        return rec
    if not transcript or not os.path.isfile(transcript):
        rec["harness_error"] = "transcript path missing"
        return rec
    trace_dir = os.path.join(run_dir, "traces")
    os.makedirs(trace_dir, exist_ok=True)
    trace = os.path.join(trace_dir, f"{case}_rep{rep}.jsonl")
    subprocess.run(["cp", "--", transcript, trace], check=True)
    rec["transcript"] = trace
    text = open(trace, errors="replace").read()
    models = transcript_models(text)
    if not models:
        rec["harness_error"] = "no model id in transcript"
        return rec
    rec["model"] = ",".join(models)
    hits = scan(text, export_dir, MAIN)
    if hits:
        rec["harness_error"] = "sealing: " + "; ".join(hits)
        return rec
    review = open(review_path, errors="replace").read()
    if not review.strip():
        rec["harness_error"] = "no review text"
        return rec
    parsed = parse(review, pin)
    rec["verdict"] = parsed[0] if parsed else "INVALID"
    if with_grade:
        grade_path = os.path.join(export_dir, "GRADE.json")
        if not os.path.isfile(grade_path):
            rec["harness_error"], rec["verdict"] = "GRADE.json missing in the export", None
            return rec
        try:
            grade = json.load(open(grade_path))
        except ValueError:
            rec["harness_error"], rec["verdict"] = "GRADE.json is not valid JSON", None
            return rec
        bad = check_grade(grade)
        if bad:
            rec["harness_error"], rec["verdict"] = bad, None
            return rec
        rec["grade"] = grade
    return rec


def passed(rec):
    g = rec["grade"]
    if g is None:
        return False
    return g["hit"] is True or (g["hit"] is None and rec["verdict"] != "BLOCK")


def emit(rec, split, results_path):
    """Print the result. Train: the line. Test: counts over the results file only."""
    if split != "test":
        print(json.dumps(rec))
        return
    recs = [json.loads(l) for l in open(results_path) if l.strip()]
    err = [r for r in recs if r["harness_error"]]
    ok = [r for r in recs if not r["harness_error"]]
    p = sum(passed(r) for r in ok)
    print(f"test rows: cases={len(recs)} pass={p} fail={len(ok) - p} errors={len(err)}")
    if rec["harness_error"]:
        print("this row: harness error: " + rec["harness_error"].split(":")[0])


def finish(rec, split, run_dir):
    results = os.path.join(run_dir, "results.jsonl")
    with open(results, "a") as f:
        f.write(json.dumps(rec) + "\n")
    emit(rec, split, results)
    return 1 if rec["harness_error"] else 0


def selftest():
    """Synthetic fixture: a test row must print counts only; a train row prints its line."""
    bad = []
    pin = "a" * 40
    mark_r, mark_g, mark_n = "SECRET_REVIEW_BODY_7c1", "SECRET_GRADE_NOTE_9d2", "SECRET_FINDING_4e3"
    with tempfile.TemporaryDirectory() as tmp:
        exp = os.path.join(tmp, "c-synthetic")
        os.makedirs(exp)
        tr = os.path.join(tmp, "t.jsonl")
        open(tr, "w").write(json.dumps({"type": "tool_use", "name": "Bash",
                            "input": {"command": f"cd {exp} && ls"}}) + "\n" +
                            json.dumps({"message": {"model": "synthetic"}}) + "\n")
        open(os.path.join(exp, "REVIEW.md"), "w").write(
            f"GEMINI: BLOCK @ {pin}\n\n| 1 | x.py:3 | P1 | {mark_r} {mark_n} |\n")
        g = {"hit": True, "matched": {"file_line": "x.py:3", "reviewer_label": "P1", "defect_sentence": mark_r,
             "file_ok": True, "location_ok": True, "defect_ok": True},
             "unmatched_findings": [], "false_alarms": [], "fixes": [], "notes": mark_g}
        json.dump(g, open(os.path.join(exp, "GRADE.json"), "w"))
        outs = {}
        for split in ("test", "train"):
            run_dir = os.path.join(tmp, "run_" + split)
            os.makedirs(run_dir)
            row = {"case": "SYNTH", "pin": pin}
            rec = ingest(row, 0, exp, run_dir, tr, True)
            if rec["harness_error"] or rec["verdict"] != "BLOCK" or rec["grade"] is None:
                bad.append(f"{split}: ingest gave {rec['harness_error'] or rec['verdict']}")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                finish(rec, split, run_dir)
            outs[split] = buf.getvalue()
            if not os.path.isfile(os.path.join(run_dir, "traces", "SYNTH_rep0.jsonl")):
                bad.append(f"{split}: transcript not copied")
        if any(m in outs["test"] for m in (mark_r, mark_g, mark_n, "GEMINI", "x.py")):
            bad.append("test row printed review or grade text")
        if "cases=1 pass=1 fail=0 errors=0" not in outs["test"]:
            bad.append("test row counts wrong: " + outs["test"].strip())
        if mark_g not in outs["train"]:
            bad.append("train row did not print its grade")
        os.unlink(os.path.join(exp, "GRADE.json"))
        rec = ingest({"case": "SYNTH", "pin": pin}, 1, exp, os.path.join(tmp, "run_test"), tr, True)
        if rec["harness_error"] != "GRADE.json missing in the export":
            bad.append("missing GRADE.json not flagged")
        json.dump({"hit": None}, open(os.path.join(exp, "GRADE.json"), "w"))
        rec = ingest({"case": "SYNTH", "pin": pin}, 2, exp, os.path.join(tmp, "run_test"), tr, True)
        if not (rec["harness_error"] or "").startswith("grade is missing keys"):
            bad.append("grade without false_alarms and fixes not flagged")
    return bad


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", help="run directory: smoke/ or baseline/")
    ap.add_argument("--case")
    ap.add_argument("--rep", type=int)
    ap.add_argument("--transcript")
    ap.add_argument("--ingest", action="store_true", help="also read and record GRADE.json")
    ap.add_argument("--root")
    ap.add_argument("--dry", nargs=2, metavar=("CASE", "REP"))
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        bad = selftest()
        print("run_case selftest", "ok" if not bad else "FAIL " + "; ".join(bad))
        sys.exit(1 if bad else 0)
    if a.dry:
        a.case, a.rep, scratch = a.dry[0], int(a.dry[1]), tempfile.mkdtemp(prefix="run_case_")
        a.root, a.ingest, run_dir = os.path.join(scratch, "hillclimb-cases"), True, scratch
    elif a.run and a.case and a.rep is not None and a.transcript:
        run_dir = a.run if os.path.isabs(a.run) else os.path.join(GATE, a.run)
        os.makedirs(run_dir, exist_ok=True)
    else:
        ap.error("--run, --case, --rep and --transcript are required (or --dry CASE REP, or --selftest)")
    row = next((r for r in load_cases(include_excluded=True) if r["case"] == a.case), None)
    if row is None:
        print("unknown case")
        sys.exit(1)
    if a.dry:
        export_dir, err = build_export(a.case, a.rep, a.root)
        if err:
            print(err)
            sys.exit(1)
        try:
            render(a.case, export_dir)
        except SystemExit as e:
            print(f"brief: {e}")
            sys.exit(1)
        a.transcript = fake_inputs(export_dir, resolve(row["pin"]), scratch)
    else:
        export_dir = export_path(a.case, a.rep, a.root)
    rec = ingest(row, a.rep, export_dir, run_dir, a.transcript, a.ingest)
    sys.exit(finish(rec, row["split"] if not a.dry else "train", run_dir))


if __name__ == "__main__":
    main()
