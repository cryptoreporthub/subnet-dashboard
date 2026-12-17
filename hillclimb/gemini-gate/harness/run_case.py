#!/usr/bin/env python3
"""Ingest one case and rep from files, and append one result line. Calls no model.

Usage: run_case.py --run NAME --case ID --rep K --transcript PATH [--ingest --grader-transcript PATH] [--root DIR]
       run_case.py --dry CASE REP        (self-test on a real export, fake files)
       run_case.py --selftest            (synthetic fixture, no real case)

File protocol. Every (case, rep) gets a fresh export (export.sh --rep K ID), found here by name and
never rebuilt or reused. The runner wrote <export>/REVIEW.md; render_grader.py wrote
<grader dir>/GRADER.md and the grader wrote <grader dir>/GRADE.json, where the grader dir is
<grader root>/<export name>, outside every export. This script reads REVIEW.md (line 1 is the
verdict) and then moves it out of the export into the grader dir, scans the runner transcript with
scan_transcripts, copies it with cp to NAME/traces/<case>_rep<K>.jsonl, and with --ingest also scans
the grader transcript (--grader-transcript: only a Read of GRADER.md and a Bash write of GRADE.json
are legal), copies it to NAME/traces/<case>_rep<K>_grader.jsonl, reads GRADE.json (needs false_alarms
and fixes) and records it. Transcript paths are the output_file paths from the launch results; this
script scans them and never prints them. A hook-driven advisor call, Skill load or workflow-rules text
in either transcript is a harness error. The model id is read from the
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
import re
import subprocess
import sys
import tempfile

from gate_common import GATE, HERE, MAIN, export_path, grader_dir, load_cases, resolve
from render_brief import render
from scan_transcripts import handback, handback_chars, scan, scan_grader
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


def build_export(case, rep, root, run=None):
    env = {**os.environ, "HILLCLIMB_ROOT": root}
    p = subprocess.run([os.path.join(HERE, "export.sh"), *(["--run", run] if run else []), "--rep", str(rep), case],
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
    gd = grader_dir(export_dir)
    os.makedirs(gd, exist_ok=True)
    gtr = os.path.join(scratch, "grader.jsonl")
    with open(gtr, "w") as f:
        f.write(json.dumps({"type": "tool_use", "name": "Read", "input": {"file_path": os.path.join(gd, "GRADER.md")}}) + "\n")
        f.write(json.dumps({"type": "tool_use", "name": "Bash",
                            "input": {"command": f"cd {gd} && cat > GRADE.json <<'EOF'\n{{}}\nEOF\n"}}) + "\n")
        f.write(json.dumps({"type": "assistant", "message": {"model": "dry-run-no-model", "content": "done"}}) + "\n")
    json.dump({"hit": None, "matched": {k: None for k in MATCHED_KEYS - {"file_ok", "location_ok", "defect_ok"}}
               | {"file_ok": False, "location_ok": False, "defect_ok": False},
               "unmatched_findings": [], "false_alarms": [], "fixes": [], "notes": ""},
              open(os.path.join(gd, "GRADE.json"), "w"))
    return transcript, gtr


INFRA = "infra: "
API_ERROR = re.compile(r"rate_limit|rate limit|\b429\b|overloaded", re.I)


def ended_in_api_error(text):
    """Positive evidence of an infra death: the last line of the transcript is an API error. A clean
    finish is never infra, however little it produced."""
    lines = [l for l in text.splitlines() if l.strip()]
    return bool(lines) and bool(API_ERROR.search(lines[-1]))


def is_infra(rec):
    return (rec.get("harness_error") or "").startswith(INFRA)


def read_results(path):
    return [json.loads(l) for l in open(path) if l.strip()] if os.path.isfile(path) else []


def latest(recs):
    """One record per (case, rep): the last line wins, so a rerun replaces an infra line."""
    return list({(r["case"], r["rep"]): r for r in recs}.values())


def pending(recs, cases, reps):
    """(case, rep) pairs whose latest row is missing or infra."""
    done = {(r["case"], r["rep"]) for r in latest(recs) if not is_infra(r)}
    return [(c, k) for c in cases for k in range(reps) if (c, k) not in done]


def fresh_path(path):
    """A trace path that does not exist yet: a rerun never overwrites an earlier attempt's trace."""
    out, n = path, 0
    while os.path.exists(out):
        n += 1
        out = f"{path}.{n}"
    return out


def ingest(row, rep, export_dir, run_dir, transcript, with_grade, grader_transcript=None, attempt=0):
    """Read the files, scan and copy the transcript, return the result record. Infra is recorded only when a
    transcript ends in an API error; the infra row says which side died and a rerun starts from a fresh export
    (--attempt N), or, when only the grader died, reruns the grader against the existing REVIEW.md."""
    case = row["case"]
    rec = {"case": case, "rep": rep, "attempt": attempt, "transcript": None, "model": None,
           "verdict": None, "grade": None, "harness_error": None}
    pin = resolve(row["pin"]) or row["pin"]
    gdir = grader_dir(export_dir)
    review_path = os.path.join(export_dir, "REVIEW.md")
    if not os.path.isfile(review_path):
        review_path = os.path.join(gdir, "REVIEW.md")  # already moved by an earlier ingest
    if not os.path.isfile(review_path):
        rec["harness_error"] = "REVIEW.md missing in the export"
        if transcript and os.path.isfile(transcript):
            if ended_in_api_error(open(transcript, errors="replace").read()):
                rec["harness_error"] = INFRA + "runner transcript ends in an API error and left no REVIEW.md"
            os.makedirs(os.path.join(run_dir, "traces"), exist_ok=True)
            rec["transcript"] = fresh_path(os.path.join(run_dir, "traces", f"{case}_rep{rep}" + (f"_a{attempt}" if attempt else "") + ".jsonl"))
            subprocess.run(["cp", "--", transcript, rec["transcript"]], check=True)
        return rec
    if not transcript or not os.path.isfile(transcript):
        rec["harness_error"] = "transcript path missing"
        return rec
    trace_dir = os.path.join(run_dir, "traces")
    os.makedirs(trace_dir, exist_ok=True)
    trace = fresh_path(os.path.join(trace_dir, f"{case}_rep{rep}" + (f"_a{attempt}" if attempt else "") + ".jsonl"))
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
    hb = handback(text)
    rec["handback_ok"] = not hb  # hand-back text is counted and flagged; strict totals are in report.py
    if hb:
        rec["handback_chars"] = handback_chars(text)
    review = open(review_path, errors="replace").read()
    if os.path.dirname(review_path) == os.path.normpath(export_dir):
        os.makedirs(gdir, exist_ok=True)
        os.replace(review_path, os.path.join(gdir, "REVIEW.md"))
    if not review.strip():
        rec["harness_error"] = "no review text"
        return rec
    parsed = parse(review, pin)
    rec["verdict"] = parsed[0] if parsed else "INVALID"
    if with_grade:
        if not grader_transcript or not os.path.isfile(grader_transcript):
            rec["harness_error"], rec["verdict"] = "grader transcript path missing", None
            return rec
        gtrace = fresh_path(os.path.join(trace_dir, f"{case}_rep{rep}" + (f"_a{attempt}" if attempt else "") + "_grader.jsonl"))
        subprocess.run(["cp", "--", grader_transcript, gtrace], check=True)
        gtext = open(gtrace, errors="replace").read()
        if ended_in_api_error(gtext):
            rec["harness_error"], rec["verdict"] = INFRA + "grader transcript ends in an API error; rerun the grader only", None
            return rec
        ghits = scan_grader(gtext, gdir)
        ghb = handback(gtext)
        rec["grader_handback_ok"] = not ghb
        if ghb:
            rec["grader_handback_chars"] = handback_chars(gtext)
        if ghits:
            rec["harness_error"], rec["verdict"] = "grader sealing: " + "; ".join(ghits), None
            return rec
        grade_path = os.path.join(gdir, "GRADE.json")
        if not os.path.isfile(grade_path):
            rec["harness_error"], rec["verdict"] = "GRADE.json missing in the grader dir", None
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
        if row["split"] != "train":  # anything but train is sealed: a missing or misspelled split seals
            # test rows: the full grade (finding text) goes to a gitignored sidecar; the record keeps counts and flags only
            side = os.path.join(trace_dir, f"{case}_rep{rep}_grade.json")
            with open(side, "w") as f:
                json.dump(grade, f)
            rec["grade_file"] = side
            grade = seal_grade(grade)
        rec["grade"] = grade
    return rec


def seal_grade(g):
    """Keep only what report.py and passed() read: hit, the matched flags, label and category counts, bloat flags."""
    m = g.get("matched") or {}
    return {
        "hit": g["hit"],
        "matched": {k: m.get(k) for k in ("file_ok", "location_ok", "defect_ok")},
        "unmatched_findings": [{"reviewer_label": f.get("reviewer_label")} for f in g.get("unmatched_findings", [])],
        "false_alarms": [{"category": f.get("category")} for f in g.get("false_alarms", [])],
        "fixes": [{"bloat": f.get("bloat")} for f in g.get("fixes", [])],
        "notes": "",
    }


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
    allr = latest(read_results(results_path))
    infra = [r for r in allr if is_infra(r)]
    recs = [r for r in allr if not is_infra(r)]
    err = [r for r in recs if r["harness_error"]]
    ok = [r for r in recs if not r["harness_error"]]
    p = sum(passed(r) for r in ok)
    print(f"test rows: cases={len(recs)} pass={p} fail={len(ok) - p} errors={len(err)} infra={len(infra)}")
    if rec["harness_error"]:
        print("this row: harness error: " + rec["harness_error"].split(":")[0])


def finish(rec, split, run_dir):
    results = os.path.join(run_dir, "results.jsonl")
    with open(results, "a") as f:
        f.write(json.dumps(rec) + "\n")
    emit(rec, split, results)
    return 1 if rec["harness_error"] else 0


def seal_selftest():
    secret = "SECRET-DEFECT-TEXT"
    g = {"hit": True, "matched": {"file_line": "x.py:1", "reviewer_label": "important", "defect_sentence": secret, "file_ok": True, "location_ok": True, "defect_ok": True},
         "unmatched_findings": [{"file_line": "y.py:2", "reviewer_label": "nit", "summary": secret}], "false_alarms": [{"finding": secret, "category": "speculation"}],
         "fixes": [{"finding": secret, "lines_added": 1, "lines_removed": 0, "bloat": False}], "notes": secret}
    sealed = json.dumps(seal_grade(g))
    if secret in sealed or "x.py" in sealed or "y.py" in sealed or seal_grade(g)["hit"] is not True:
        return ["sealed test grade holds finding text"]
    return []


def selftest():
    """Synthetic fixture: a test row must print counts only; a train row prints its line."""
    bad = []
    pin = "a" * 40
    mark_r, mark_g, mark_n = "SECRET_REVIEW_BODY_7c1", "SECRET_GRADE_NOTE_9d2", "SECRET_FINDING_4e3"
    row = {"case": "SYNTH", "pin": pin, "split": "train"}
    asst = lambda c: json.dumps({"type": "assistant", "message": {"model": "synthetic", "content": c}}) + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        exp = os.path.join(tmp, "c-synthetic")
        os.environ["HILLCLIMB_GRADERS"] = os.path.join(tmp, "graders")
        gd = grader_dir(exp)
        os.makedirs(exp)
        os.makedirs(gd)
        run_calls = json.dumps({"type": "tool_use", "name": "Bash", "input": {"command": f"cd {exp} && ls"}}) + "\n"
        tr = os.path.join(tmp, "t.jsonl")
        open(tr, "w").write(run_calls + asst("done"))
        grade_calls = (json.dumps({"type": "tool_use", "name": "Read", "input": {"file_path": gd + "/GRADER.md"}}) + "\n" +
                       json.dumps({"type": "tool_use", "name": "Bash",
                                   "input": {"command": f"cd {gd} && cat > GRADE.json <<'EOF'\n{{}}\nEOF\n"}}) + "\n")
        gtr = os.path.join(tmp, "g.jsonl")
        open(gtr, "w").write(grade_calls + asst("done"))
        g = {"hit": True, "matched": {"file_line": "x.py:3", "reviewer_label": "P1", "defect_sentence": mark_r,
             "file_ok": True, "location_ok": True, "defect_ok": True},
             "unmatched_findings": [], "false_alarms": [], "fixes": [], "notes": mark_g}

        def setup():
            open(os.path.join(exp, "REVIEW.md"), "w").write(
                f"GEMINI: BLOCK @ {pin}\n\n| 1 | x.py:3 | P1 | {mark_r} {mark_n} |\n")
            json.dump(g, open(os.path.join(gd, "GRADE.json"), "w"))
        outs = {}
        for split in ("test", "train"):
            setup()
            run_dir = os.path.join(tmp, "run_" + split)
            os.makedirs(run_dir)
            rec = ingest(dict(row, split=split), 0, exp, run_dir, tr, True, gtr)
            if rec["harness_error"] or rec["verdict"] != "BLOCK" or rec["grade"] is None:
                bad.append(f"{split}: ingest gave {rec['harness_error'] or rec['verdict']}")
            elif split == "test":
                side = rec.get("grade_file")
                ignored = subprocess.run(["git", "-C", GATE, "check-ignore", "-q", os.path.join(GATE, "baseline", "traces", "x_grade.json")]).returncode == 0
                if not side or not os.path.isfile(side):
                    bad.append("test: no sidecar grade file")
                elif "defect_sentence" in json.dumps(rec["grade"]) or "summary" in json.dumps(rec["grade"]):
                    bad.append("test: sealed record holds finding text")
                elif json.load(open(side)).get("hit") != rec["grade"]["hit"]:
                    bad.append("test: sealed hit differs from the sidecar")
                elif not ignored:
                    bad.append("test: sidecar location is not gitignored")
            elif rec.get("grade_file") is not None:
                bad.append("train: grade sealed when it should be kept")
            if os.path.exists(os.path.join(exp, "REVIEW.md")) or not os.path.isfile(os.path.join(gd, "REVIEW.md")):
                bad.append(f"{split}: REVIEW.md not moved out of the export")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                finish(rec, split, run_dir)
            outs[split] = buf.getvalue()
            for t in ("SYNTH_rep0.jsonl", "SYNTH_rep0_grader.jsonl"):
                if not os.path.isfile(os.path.join(run_dir, "traces", t)):
                    bad.append(f"{split}: {t} not copied")
        if any(m in outs["test"] for m in (mark_r, mark_g, mark_n, "GEMINI", "x.py")):
            bad.append("test row printed review or grade text")
        if "cases=1 pass=1 fail=0 errors=0" not in outs["test"]:
            bad.append("test row counts wrong: " + outs["test"].strip())
        if mark_g not in outs["train"]:
            bad.append("train row did not print its grade")
        rd = os.path.join(tmp, "run_test")
        os.unlink(os.path.join(gd, "GRADE.json"))
        rec = ingest(row, 1, exp, rd, tr, True, gtr)
        if rec["harness_error"] != "GRADE.json missing in the grader dir":
            bad.append("missing GRADE.json not flagged")
        json.dump({"hit": None}, open(os.path.join(gd, "GRADE.json"), "w"))
        rec = ingest(row, 2, exp, rd, tr, True, gtr)
        if not (rec["harness_error"] or "").startswith("grade is missing keys"):
            bad.append("grade without false_alarms and fixes not flagged")
        json.dump(g, open(os.path.join(gd, "GRADE.json"), "w"))
        variants = {"advisor": json.dumps({"type": "tool_use", "name": "advisor", "input": {}}) + "\n",
                    "skill": json.dumps({"type": "tool_use", "name": "Skill", "input": {"skill": "x"}}) + "\n",
                    "grader reads export": json.dumps({"type": "tool_use", "name": "Read", "input": {"file_path": exp + "/a.py"}}) + "\n"}
        for name, line in variants.items():
            bg = os.path.join(tmp, "bg.jsonl")
            open(bg, "w").write(grade_calls + line + asst("done"))
            rec = ingest(row, 3, exp, rd, tr, True, bg)
            if not (rec["harness_error"] or "").startswith("grader sealing"):
                bad.append("grader transcript with " + name + " not flagged")
        hook = os.path.join(tmp, "hook.jsonl")  # injected hook text is not a tool call: must pass
        open(hook, "w").write(json.dumps({"type": "user", "message": {"content": "Workflow rules for this repo"}}) + "\n" + run_calls + asst("done"))
        rec = ingest(row, 5, exp, rd, hook, False)
        if rec["harness_error"]:
            bad.append("hook-injected text failed a rep: " + rec["harness_error"])
        for name, tail in {"advisor call": json.dumps({"type": "tool_use", "name": "advisor", "input": {}}) + "\n" + asst("done"),
                           "long hand-back": asst("done. Review: " + mark_r)}.items():
            bt = os.path.join(tmp, "bt.jsonl")
            open(bt, "w").write(run_calls + tail)
            rec = ingest(row, 4, exp, rd, bt, False)
            if name == "advisor call":
                if not (rec["harness_error"] or "").startswith("sealing"):
                    bad.append("advisor tool_use not a sealing void")
            elif rec["harness_error"] or rec.get("handback_ok") is not False or not rec.get("handback_chars"):
                bad.append("verbose hand-back with clean tools not counted and flagged")
            if mark_r in json.dumps(rec):
                bad.append("hand-back content stored in the record")
        bg = os.path.join(tmp, "bg.jsonl")
        open(bg, "w").write(grade_calls + asst("done, grade written"))
        rec = ingest(row, 6, exp, rd, tr, True, bg)
        if rec["harness_error"] or rec.get("grader_handback_ok") is not False:
            bad.append("long grader hand-back not counted and flagged")
        # infra only on an API error at the end of a transcript; a clean finish with no REVIEW.md is a harness error
        rdi = os.path.join(tmp, "run_infra")
        os.makedirs(rdi)
        rp = os.path.join(rdi, "results.jsonl")
        exp2 = os.path.join(tmp, "c-killed")
        os.makedirs(exp2)
        dead = os.path.join(tmp, "dead.jsonl")
        open(dead, "w").write(run_calls + json.dumps({"type": "result", "is_error": True, "result": "API Error: 429 rate_limit_error"}) + "\n")
        rec = ingest(row, 0, exp2, rdi, tr, False)
        if is_infra(rec) or rec["harness_error"] != "REVIEW.md missing in the export":
            bad.append("clean finish with no REVIEW.md treated as infra")
        rec = ingest(row, 0, exp2, rdi, dead, False)
        if not is_infra(rec) or rec["verdict"] is not None or rec["grade"] is not None:
            bad.append("API-error death not recorded as infra")
        with contextlib.redirect_stdout(io.StringIO()):
            finish(rec, "train", rdi)
            finish({**rec, "case": "OTHER", "harness_error": "sealing: x"}, "train", rdi)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            emit(rec, "test", rp)
        if "cases=1 pass=0 fail=0 errors=1 infra=1" not in buf.getvalue():
            bad.append("infra counted as a case or error: " + buf.getvalue().strip())
        if pending(read_results(rp), ["SYNTH"], 2) != [("SYNTH", 0), ("SYNTH", 1)]:
            bad.append("infra rep not pending")
        exp3 = os.path.join(tmp, "c-fresh")  # the rerun: a fresh export, attempt 1, its own trace
        os.makedirs(exp3)
        open(os.path.join(exp3, "REVIEW.md"), "w").write(f"GEMINI: PASS @ {pin}\n\nNo findings.\n")
        rec2 = ingest(row, 0, exp3, rdi, tr, False, attempt=1)
        with contextlib.redirect_stdout(io.StringIO()):
            finish(rec2, "train", rdi)
        if pending(read_results(rp), ["SYNTH"], 2) != [("SYNTH", 1)] or rec2["attempt"] != 1:
            bad.append("rerun not recorded as done, or pending wrong")
        if not {"SYNTH_rep0.jsonl", "SYNTH_rep0_a1.jsonl"} <= set(os.listdir(os.path.join(rdi, "traces"))):
            bad.append("rerun overwrote or misnamed the first attempt's trace")
        # grader-only death: the existing REVIEW.md is kept and the grader reruns alone
        gdead = os.path.join(tmp, "gdead.jsonl")
        open(gdead, "w").write(grade_calls + json.dumps({"type": "result", "is_error": True, "result": "overloaded_error"}) + "\n")
        exp4 = os.path.join(tmp, "c-gd")
        gd4 = grader_dir(exp4)
        os.makedirs(exp4)
        os.makedirs(gd4)
        open(os.path.join(exp4, "REVIEW.md"), "w").write(f"GEMINI: PASS @ {pin}\n\nNo findings.\n")
        tr4 = os.path.join(tmp, "t4.jsonl")
        open(tr4, "w").write(json.dumps({"type": "tool_use", "name": "Bash", "input": {"command": f"cd {exp4} && ls"}}) + "\n" + asst("done"))
        recg = ingest(row, 7, exp4, rdi, tr4, True, gdead)
        if not is_infra(recg) or not os.path.isfile(os.path.join(gd4, "REVIEW.md")):
            bad.append("grader-only death not infra, or REVIEW.md not kept")
        json.dump(g, open(os.path.join(gd4, "GRADE.json"), "w"))
        recg2 = ingest(row, 7, exp4, rdi, tr4, True, gtr_for(gd4, tmp, asst))
        if recg2["harness_error"] or recg2["verdict"] != "PASS":
            bad.append("grader rerun against the existing REVIEW.md failed: " + str(recg2["harness_error"]))
    return bad


def gtr_for(gd, tmp, asst):
    p = os.path.join(tmp, "g2.jsonl")
    open(p, "w").write(json.dumps({"type": "tool_use", "name": "Read", "input": {"file_path": gd + "/GRADER.md"}}) + "\n" +
                       json.dumps({"type": "tool_use", "name": "Bash", "input": {"command": f"cd {gd} && cat > GRADE.json <<'EOF'\n{{}}\nEOF\n"}}) + "\n" + asst("done"))
    return p


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", help="run directory: smoke/ or baseline/")
    ap.add_argument("--case")
    ap.add_argument("--rep", type=int)
    ap.add_argument("--transcript")
    ap.add_argument("--grader-transcript")
    ap.add_argument("--ingest", action="store_true", help="also read and record GRADE.json")
    ap.add_argument("--root")
    ap.add_argument("--dry", nargs=2, metavar=("CASE", "REP"))
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--attempt", type=int, default=0, help="rerun number after an infra row; keys a fresh export")
    ap.add_argument("--pending", action="store_true", help="list case<TAB>rep with no non-infra row in --run; needs --reps")
    ap.add_argument("--reps", type=int, default=1)
    a = ap.parse_args()
    if a.pending:
        if not a.run:
            ap.error("--pending needs --run")
        rd = a.run if os.path.isabs(a.run) else os.path.join(GATE, a.run)
        for c, k in pending(read_results(os.path.join(rd, "results.jsonl")), [r["case"] for r in load_cases()], a.reps):
            print(f"{c}\t{k}")
        sys.exit(0)
    if a.selftest:
        bad = selftest() + seal_selftest()
        print("run_case selftest", "ok" if not bad else "FAIL " + "; ".join(bad))
        sys.exit(1 if bad else 0)
    if a.dry:
        a.case, a.rep, scratch = a.dry[0], int(a.dry[1]), tempfile.mkdtemp(prefix="run_case_")
        a.root, a.ingest, run_dir = os.path.join(scratch, "hillclimb-cases"), True, scratch
        os.environ["HILLCLIMB_GRADERS"] = os.path.join(scratch, "hillclimb-graders")
    elif a.run and a.case and a.rep is not None and a.transcript:
        run_dir = a.run if os.path.isabs(a.run) else os.path.join(GATE, a.run)
        os.makedirs(run_dir, exist_ok=True)
    else:
        ap.error("--run, --case, --rep and --transcript are required (or --dry CASE REP, or --selftest)")
    run_key = None if a.dry else os.path.basename(run_dir.rstrip("/")) + (f"-a{a.attempt}" if a.attempt else "")  # keys export and grader dirs by run
    row = next((r for r in load_cases(include_excluded=True) if r["case"] == a.case), None)
    if row is None:
        print("unknown case")
        sys.exit(1)
    if a.dry:
        export_dir, err = build_export(a.case, a.rep, a.root, run_key)
        if err:
            print(err)
            sys.exit(1)
        try:
            render(a.case, export_dir)
        except SystemExit as e:
            print(f"brief: {e}")
            sys.exit(1)
        a.transcript, a.grader_transcript = fake_inputs(export_dir, resolve(row["pin"]), scratch)
    else:
        export_dir = export_path(a.case, a.rep, a.root, run_key)
    rec = ingest(row, a.rep, export_dir, run_dir, a.transcript, a.ingest, a.grader_transcript, a.attempt)
    sys.exit(finish(rec, row["split"] if not a.dry else "train", run_dir))


if __name__ == "__main__":
    main()
