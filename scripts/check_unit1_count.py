"""Fail the Unit 1 gate unless the junit file shows the expected number of passing tests.

Usage: python scripts/check_unit1_count.py reports/unit1-junit.xml

A deselect in pytest configuration or in a conftest hook can shrink the run and still
exit 0, so the count is checked outside pytest, from the junit file. This does not stop
a conftest that adds other tests to reach the floor, or a hook that rewrites the junit
file. Those are left to PR review (see tests/test_1578_ci_lists_in_sync.py).
"""
import sys
import xml.etree.ElementTree as ET

# 1009 passed on a local Python 3.12 run of `bash scripts/gated_unit1_pytest.sh`:
# measured locally; the first CI run confirms.
MIN_PASSED = 1009


def _total(suites, name):
    return sum(int(suite.get(name, 0)) for suite in suites)


def main(argv):
    if len(argv) != 2:
        print("usage: check_unit1_count.py <junit.xml>")
        return 1
    path = argv[1]
    try:
        suites = list(ET.parse(path).getroot().iter("testsuite"))
    except (OSError, ET.ParseError) as exc:
        print(f"unit1 count FAILED: cannot read {path}: {exc}")
        return 1
    if not suites:
        print(f"unit1 count FAILED: no <testsuite> in {path}")
        return 1
    tests, failures, errors, skipped = (
        _total(suites, name) for name in ("tests", "failures", "errors", "skipped")
    )
    passed = tests - failures - errors - skipped
    if failures or errors:
        print(f"unit1 count FAILED: {failures} failures, {errors} errors")
        return 1
    if passed < MIN_PASSED:
        print(f"unit1 count FAILED: {passed} passed, expected at least {MIN_PASSED} ({tests} collected, {skipped} skipped)")
        return 1
    print(f"unit1 count ok: {passed} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
