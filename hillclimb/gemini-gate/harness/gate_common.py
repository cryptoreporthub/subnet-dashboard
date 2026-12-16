"""Shared helpers: read cases.tsv, resolve pins against the main clone."""
import csv
import hashlib
import os
import re
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.dirname(HERE)
MAIN = subprocess.check_output(
    ["git", "-C", HERE, "rev-parse", "--show-toplevel"], text=True).strip()
HEX40 = re.compile(r"^[0-9a-f]{40}$")
FIELDS = ["case", "pr", "kind", "pin", "base", "split",
          "expected_verdict", "severity", "expected_findings", "fix_check", "patch", "ground_truth"]


def load_cases(include_excluded=False):
    with open(os.path.join(GATE, "cases.tsv"), newline="") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    return [r for r in rows if include_excluded or r["split"] != "excluded"]


def resolve(rev):
    """Full 40-hex commit sha for a possibly short rev, or None."""
    p = subprocess.run(
        ["git", "-C", MAIN, "rev-parse", "--verify", "--quiet", rev + "^{commit}"],
        capture_output=True, text=True)
    out = p.stdout.strip()
    return out if p.returncode == 0 and HEX40.match(out) else None


def base_is_commit(row):
    return bool(HEX40.match(row["base"]))


def export_path(case, rep, root=None, run=None):
    """Absolute export dir for a case and rep: the same opaque name export.sh builds."""
    root = root or os.environ.get("HILLCLIMB_ROOT") or os.path.join(os.environ.get("TMPDIR", "/tmp"), "hillclimb-cases")
    return os.path.join(root, "c-" + hashlib.sha256(f"{run + ':' if run else ''}{case}:{rep}".encode()).hexdigest()[:12])


def grader_dir(export_dir):
    """Grader dir for an export: <grader root>/<export name>. The grader root is $HILLCLIMB_GRADERS or
    $TMPDIR/hillclimb-graders, never inside or beside the exports."""
    root = os.environ.get("HILLCLIMB_GRADERS") or os.path.join(os.environ.get("TMPDIR", "/tmp"), "hillclimb-graders")
    return os.path.join(root, os.path.basename(os.path.normpath(export_dir)))
