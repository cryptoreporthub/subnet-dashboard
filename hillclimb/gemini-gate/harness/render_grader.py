#!/usr/bin/env python3
"""Render grader_prompt.md for one case into <grader dir>/GRADER.md. Prints only the word OK.

Reads <export>/REVIEW.md (the runner's review) and the case's expected findings; only
{expected_findings} and {review} are filled. The grader dir is <grader root>/<export name>, outside
every export, so the key never sits in a directory a runner can read. The text is written there and
never printed, so a test row's review and key stay out of the orchestrator's context.
Refuses (no GRADER.md left behind) if the case id, the PR number, a fix sha or the fix_check text
would be visible (the review is checked too: a runner that quotes them has seen the key).
Usage: render_grader.py CASE EXPORT_DIR
"""
import os
import re
import sys

from gate_common import GATE, grader_dir, load_cases
from render_brief import REPO_NAMES

HEX = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])")


def render(case_id, review):
    row = next((r for r in load_cases() if r["case"] == case_id), None)
    if row is None:
        raise SystemExit(f"unknown or excluded case: {case_id}")
    text = open(os.path.join(GATE, "harness", "grader_prompt.md")).read()
    parts = re.split(r"\{expected_findings\}|\{review\}", text)
    if len(parts) != 3 or text.count("{expected_findings}") != 1 or text.count("{review}") != 1:
        raise SystemExit("grader_prompt.md must hold {expected_findings} then {review} once each")
    left = re.findall(r"\{[a-z_]+\}", "".join(parts))
    if left:
        raise SystemExit(f"unfilled placeholders: {left}")
    out = parts[0] + row["expected_findings"] + parts[1] + review + parts[2]
    own = (row["pin"] + row["base"]).lower()
    shas = {h for h in HEX.findall((row["fix_check"] + " " + row["pr"]).lower()) if h not in own}
    secrets = {row["case"], row["pr"], re.sub(r"\D", "", row["case"]), *shas}
    for secret in sorted(s for s in secrets if s):
        if re.search(r"(?<![0-9A-Za-z])" + re.escape(secret) + r"(?![0-9A-Za-z])", out, re.I):
            raise SystemExit("rendered grader prompt leaks a blinded token (case id, PR, fix sha or repo name)")
    fix = row["fix_check"].strip()
    if fix and fix.lower() in out.lower():
        raise SystemExit("rendered grader prompt contains the fix_check text")
    return out


def render_to_export(case_id, export_dir):
    if not os.path.isabs(export_dir):
        raise SystemExit(f"export path is not absolute: {export_dir}")
    gdir = grader_dir(export_dir)
    os.makedirs(gdir, exist_ok=True)
    if os.path.lexists(os.path.join(gdir, "GRADE.json")):
        raise SystemExit("grader dir already holds GRADE.json: a rerun must use a fresh run name")
    out_path = os.path.join(gdir, "GRADER.md")
    if os.path.lexists(out_path):
        os.unlink(out_path)
    review_path = os.path.join(export_dir, "REVIEW.md")
    if not os.path.isfile(review_path):
        # ingest moves REVIEW.md into the grader dir; render reads it from there
        review_path = os.path.join(gdir, "REVIEW.md")
    if not os.path.isfile(review_path):
        raise SystemExit("REVIEW.md missing in the export and in the grader dir")
    text = render(case_id, open(review_path, errors="replace").read())
    with open(out_path, "w") as f:
        f.write(text)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    render_to_export(sys.argv[1], sys.argv[2])
    print("OK")
