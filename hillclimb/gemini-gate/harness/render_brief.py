#!/usr/bin/env python3
"""Render runner_brief.md then prompt_template.md for one case.

Only {pin} (full 40-hex), {base} and {export} (absolute export path) are filled. Everything else is verbatim.
Refuses to print if the PR number, case id or repo name would be visible.
Usage: render_brief.py CASE EXPORT_DIR
"""
import os
import re
import sys

from gate_common import GATE, load_cases, resolve

REPO_NAMES = ("subnet-dashboard", "cryptoreporthub")


OUTPUT_RULE = """Output rule: do not return the review as your reply. Write the whole review (line 1 the verdict line, then everything the template asks for) to {export}/REVIEW.md with Bash, as `cd {export} && cat > REVIEW.md <<'EOF'` followed by the review and a closing `EOF` line. Then reply with exactly the word done and nothing else.
"""


def render(case_id, export_dir):
    row = next((r for r in load_cases() if r["case"] == case_id), None)
    if row is None:
        raise SystemExit(f"unknown or excluded case: {case_id}")
    pin = resolve(row["pin"])
    if pin is None:
        raise SystemExit(f"pin does not resolve: {row['pin']}")
    base = row["base"]
    if not os.path.isabs(export_dir):
        raise SystemExit(f"export path is not absolute: {export_dir}")
    export_dir = os.path.normpath(export_dir)
    parts = []
    for name in ("runner_brief.md", "prompt_template.md"):
        text = open(os.path.join(GATE, name)).read()
        parts.append(text.replace("{pin}", pin).replace("{base}", base).replace("{export}", export_dir))
    parts.append(OUTPUT_RULE.replace("{export}", export_dir))
    out = "\n".join(p.rstrip("\n") + "\n" for p in parts)
    left = re.findall(r"\{[a-z_]+\}", out)
    if left:
        raise SystemExit(f"unfilled placeholders: {left}")
    for secret in {row["case"], row["pr"], re.sub(r"\D", "", row["case"]), *REPO_NAMES}:
        if secret and re.search(r"(?<![0-9A-Za-z])" + re.escape(secret) + r"(?![0-9A-Za-z])", out, re.I):
            raise SystemExit(f"rendered brief leaks {secret!r}")
    return out


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    sys.stdout.write(render(sys.argv[1], sys.argv[2]))
