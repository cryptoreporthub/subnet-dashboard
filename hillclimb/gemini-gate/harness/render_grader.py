#!/usr/bin/env python3
"""Render grader_prompt.md for one case and one review text.

Only {expected_findings} (the row's cell) and {review} (the runner's review) are filled.
Refuses to print if the case id, the PR number, a fix sha or the fix_check text would be visible
(the review is checked too: a runner that quotes them has seen the key).
Usage: render_grader.py CASE REVIEW_FILE
"""
import os
import re
import sys

from gate_common import GATE, load_cases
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
    secrets = {row["case"], row["pr"], re.sub(r"\D", "", row["case"]), *REPO_NAMES, *shas}
    for secret in sorted(s for s in secrets if s):
        if re.search(r"(?<![0-9A-Za-z])" + re.escape(secret) + r"(?![0-9A-Za-z])", out, re.I):
            raise SystemExit(f"rendered grader prompt leaks {secret!r}")
    fix = row["fix_check"].strip()
    if fix and fix.lower() in out.lower():
        raise SystemExit("rendered grader prompt contains the fix_check text")
    return out


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    sys.stdout.write(render(sys.argv[1], open(sys.argv[2]).read()))
