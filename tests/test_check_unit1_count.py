import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "scripts/check_unit1_count.py"


def _junit(tmp_path, tests, failures=0, errors=0, skipped=0, wrap=True):
    suite = (
        f'<testsuite name="pytest" errors="{errors}" failures="{failures}" '
        f'skipped="{skipped}" tests="{tests}"></testsuite>'
    )
    path = tmp_path / "junit.xml"
    path.write_text(f"<testsuites>{suite}</testsuites>" if wrap else suite, encoding="utf-8")
    return path


def _run(path):
    return subprocess.run(
        [sys.executable, str(CHECKER), str(path)], capture_output=True, text=True
    )


def test_1005_passed_exits_zero(tmp_path):
    result = _run(_junit(tmp_path, 1005))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "unit1 count ok: 1005 passed" in result.stdout


def test_a_bare_testsuite_root_is_read(tmp_path):
    assert _run(_junit(tmp_path, 1005, wrap=False)).returncode == 0


def test_a_missing_file_exits_one(tmp_path):
    result = _run(tmp_path / "nope.xml")
    assert result.returncode == 1
    assert "nope.xml" in result.stdout + result.stderr


def test_one_failure_exits_one(tmp_path):
    assert _run(_junit(tmp_path, 1005, failures=1)).returncode == 1


def test_one_error_exits_one(tmp_path):
    assert _run(_junit(tmp_path, 1005, errors=1)).returncode == 1


def test_one_passed_exits_one(tmp_path):
    result = _run(_junit(tmp_path, 1))
    assert result.returncode == 1
    assert "1 passed" in result.stdout + result.stderr


def test_skips_do_not_count_as_passed(tmp_path):
    assert _run(_junit(tmp_path, 1005, skipped=1)).returncode == 1


def test_an_unparseable_file_exits_one(tmp_path):
    path = tmp_path / "junit.xml"
    path.write_text("<testsuites><oops", encoding="utf-8")
    assert _run(path).returncode == 1
