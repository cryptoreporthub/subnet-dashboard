"""Fail the Unit 1 gate unless the junit file shows the expected number of passing tests.

Usage: python scripts/check_unit1_count.py reports/unit1-junit.xml

pytest configuration (addopts, python_functions, a conftest hook) can deselect tests
and still exit 0, so the count is checked outside pytest, from the junit file.
"""
import sys
import xml.etree.ElementTree as ET

# Measured on a local Python 3.12 run of `bash scripts/gated_unit1_pytest.sh` (1005 passed).
# The first CI run of this check confirms it; CI run 48028297759 measured 995 before the
# guard tests in tests/test_1578_ci_lists_in_sync.py were added.
MIN_PASSED = 1005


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
