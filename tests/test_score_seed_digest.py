"""The shipped score-snapshot seed must still match the scorer code it was built from."""

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_the_score_snapshot_seed_passes_its_check():
    result = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "check_score_snapshot_seed.py")],
        cwd=ROOT, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
