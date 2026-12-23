from pathlib import Path
import re

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/unit1-slice.yml"
GATED = ROOT / "scripts/gated_unit1_pytest.sh"
TEST_FILE = "tests/test_1578_ci_lists_in_sync.py"

GATED_ONLY = {
    "tests/test_dev_radar.py": "Additional local integration coverage",
    "tests/test_endpoint_contract.py": "Additional endpoint coverage",
    "tests/test_graded_chat.py": "Additional local integration coverage",
    "tests/test_phase3_mid_guards_orphan_revive.py": "Specific resolver timing check",
    "tests/test_prediction_loop_closure.py": "Additional closure coverage",
    "tests/test_predictions_write_race.py": "Additional ledger race coverage",
    "tests/test_resolver_scheduler.py": "Additional scheduler coverage",
    "tests/test_tribunal_hero_live.py": "Additional dashboard contract coverage",
}


TEST_PATH = r"tests/test_[\w]+\.py"
PYTEST_CALL = 'python -m pytest --rootdir=. -c /dev/null -o pythonpath="$ROOT" -q \\'
COMMAND = re.compile(rf"^\s*(exec )?{re.escape(PYTEST_CALL)}$")
ARGUMENT = re.compile(rf"^\s*({TEST_PATH})(::\w+)?( \\)?$")
JUNIT_ARG = "--junitxml=reports/unit1-junit.xml \\"


def _command_block(text):
    """The backslash-continued pytest command, exactly as the shell reads it.

    The first line must be exactly PYTEST_CALL (the script may prefix 'exec'), and
    every line after it must be one bare test path, until the first line that does not
    end in a backslash. Anything else is rejected: a comment, a flag such as --co or
    -k, a node id, a quoted path, a forwarded "$@", or a wrapper. In bash a comment on a
    continuation line ends the command there, so a commented last argument is silently
    not run, and flags change which tests run without changing which paths are listed.
    """
    lines = text.splitlines()
    starts = [i for i, line in enumerate(lines) if COMMAND.match(line)]
    assert starts, "no pinned pytest command line found"
    assert len(starts) == 1, "more than one pinned pytest command line"
    index = starts[0]
    block = [lines[index]]
    while block[-1].endswith("\\") and index + 1 < len(lines):
        index += 1
        line = lines[index]
        assert "#" not in line, f"comment inside the pytest argument list: {line.strip()!r}"
        assert ARGUMENT.match(line) or line.strip() == JUNIT_ARG, (
            f"unexpected content in the pytest argument list: {line.strip()!r}"
        )
        block.append(line)
    return block


def _pytest_arguments(text):
    paths = []
    for line in _command_block(text)[1:]:
        match = ARGUMENT.match(line)
        if match is None:
            continue
        path, node_id = match.group(1), match.group(2)
        assert node_id is None or path in GATED_ONLY, (
            f"a node id narrows a test path that is not allowed one: {line.strip()!r}"
        )
        paths.append(path)
    assert len(paths) == len(set(paths)), "a test path is listed twice"
    return set(paths)


def _listed():
    return _pytest_arguments(_gated())


def test_the_workflow_carries_no_test_list():
    """One list: the script owns it, the workflow only calls the script."""
    assert "tests/test_" not in _workflow()


def test_sync_and_judge_failure_modules_are_in_the_test_list():
    for module in (
        TEST_FILE,
        "tests/test_judge_failure_keeps_pick.py",
        "tests/test_judge_failure_reconciles_later.py",
    ):
        assert module in _listed(), module


STACK_MODULES = (
    "tests/test_1578_backfill_route_refusal.py",
    "tests/test_1578_null_scheduler_block.py",
    "tests/test_conflict_return_matches_committed.py",
    "tests/test_epoch_reset_keeps_long_pick.py",
    "tests/test_epoch_reset_reheal_reads_custom_ledger.py",
    "tests/test_expire_conflict_not_reported.py",
    "tests/test_expire_conflict_stats.py",
    "tests/test_pick_finalize_retry.py",
    "tests/test_pick_scheduler_duplicate_reread.py",
    "tests/test_pick_survives_judge_failure.py",
    "tests/test_prediction_loop_fail_closed.py",
    "tests/test_reconcile_unreadable_book.py",
    "tests/test_recovery_finalize_once_per_sweep.py",
    "tests/test_recovery_retry_capture.py",
    "tests/test_recovery_retry_keeps_capture.py",
    "tests/test_recovery_unreadable_book_fail_closed.py",
    "tests/test_reheal_missing_row_lands_in_custom.py",
    "tests/test_replay_terminal_rows_close.py",
    "tests/test_tracker_per_judge_close_fault.py",
)


def test_modules_added_by_the_1578_stack_are_in_the_test_list():
    assert set(STACK_MODULES) - _listed() == set()


COUNCIL_LEDGER_UNIT1 = (
    "tests/test_council_ledger_pr_c1_store.py",
    "tests/test_council_ledger_pr_c1_wiring.py",
    "tests/test_council_ledger_pr_c1_outbox.py",
    "tests/test_council_ledger_replay_freeze.py",
    "tests/test_council_ledger_owner_guard.py",
    "tests/test_council_ledger_gemini_p2_1751.py",
    "tests/test_council_ledger_parity.py",
    "tests/test_council_ledger_r4_1751.py",
    "tests/test_council_ledger_pr1751_hold_midnight.py",
    "tests/test_council_ledger_gemini_residuals.py",
    "tests/test_council_ledger_gemini_nits.py",
    "tests/test_council_ledger_pr1751_readiness_drain.py",
    "tests/test_council_ledger_m4_served_pick.py",
    "tests/test_council_ledger_m4_n1_outbox_retry.py",
    "tests/test_council_ledger_m1_stale_attempt.py",
    "tests/test_council_ledger_m3_decision_seq_order.py",
    "tests/test_council_ledger_m5_hold_blob_parity.py",
)


def test_council_ledger_unit1_modules_are_in_gated_script():
    listed_cl = {p for p in _listed() if "council_ledger" in p}
    assert listed_cl == set(COUNCIL_LEDGER_UNIT1)


def _argument_lines(text):
    return [i for i, line in enumerate(text.split("\n")) if ARGUMENT.match(line)]


def _ordinary_lines(text):
    """Argument lines for tests the real script runs whole, not only a node id."""
    return [
        i
        for i, line in enumerate(text.split("\n"))
        if ARGUMENT.match(line)
        and ARGUMENT.match(line).group(1) not in GATED_ONLY
    ]


def _edited(text, which, change, lines_of=None):
    """Copy of text with change(line) applied to the n-th test-path line of the command."""
    lines = text.split("\n")
    index = (lines_of or _argument_lines)(text)[which]
    lines[index] = change(lines[index])
    return "\n".join(lines)


def _gated():
    return GATED.read_text(encoding="utf-8")


def _workflow():
    return WORKFLOW.read_text(encoding="utf-8")


@pytest.mark.parametrize("which", [0, 5, -1], ids=["first", "middle", "last"])
def test_a_commented_out_argument_fails_the_guard(which):
    broken = _edited(_gated(), which, lambda line: line.replace(line.strip(), "# " + line.strip()))
    with pytest.raises(AssertionError, match="comment inside the pytest argument list"):
        _pytest_arguments(broken)


def test_an_inline_comment_after_an_argument_fails_the_guard():
    broken = _edited(_gated(), 5, lambda line: line + "  # flaky", _ordinary_lines)
    with pytest.raises(AssertionError, match="comment inside the pytest argument list"):
        _pytest_arguments(broken)


def test_a_comment_on_the_pytest_line_itself_fails_the_guard():
    broken = _gated().replace(PYTEST_CALL, PYTEST_CALL.replace("-q \\", "-q  # slice \\"), 1)
    assert broken != _gated()
    with pytest.raises(AssertionError, match="no pinned pytest command line"):
        _pytest_arguments(broken)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.replace(PYTEST_CALL, PYTEST_CALL.replace("-q \\", "-q --co \\"), 1),
        lambda t: t.replace(PYTEST_CALL, PYTEST_CALL.replace("-q \\", "-q -k nothing \\"), 1),
        lambda t: t.replace(PYTEST_CALL, "true || " + PYTEST_CALL, 1),
        lambda t: t.replace(PYTEST_CALL, "echo " + PYTEST_CALL, 1),
        lambda t: t.replace(PYTEST_CALL, PYTEST_CALL.replace("-q \\", "-q ; true \\"), 1),
    ],
    ids=["--co", "-k", "true-or", "echo", "semicolon"],
)
def test_a_flag_or_wrapper_on_the_pytest_line_fails_the_guard(mutate):
    broken = mutate(_gated())
    assert broken != _gated()
    with pytest.raises(AssertionError):
        _pytest_arguments(broken)


@pytest.mark.parametrize(
    "change",
    [
        lambda line: line.replace(".py", ".py::test_one"),
        lambda line: f'"{line.strip()}"' if not line.rstrip().endswith("\\") else line.replace(line.strip().split()[0], f'"{line.strip().split()[0]}"'),
        lambda line: line.replace("tests/", "--deselect tests/"),
        lambda line: line.replace("tests/", "--ignore=tests/"),
        lambda line: line + " || true",
    ],
    ids=["node-id", "quoted", "--deselect", "--ignore", "or-true"],
)
def test_an_argument_that_is_not_a_bare_test_path_fails_the_guard(change):
    broken = _edited(_gated(), 5, change, _ordinary_lines)
    assert broken != _gated()
    with pytest.raises(
        AssertionError, match="unexpected content|narrows a test path"
    ):
        _pytest_arguments(broken)


def test_a_duplicated_path_fails_the_guard():
    lines = _gated().split("\n")
    ordinary = _ordinary_lines(_gated())
    lines[ordinary[1]] = lines[ordinary[0]]
    with pytest.raises(AssertionError, match="listed twice"):
        _pytest_arguments("\n".join(lines))


def test_a_space_after_a_backslash_fails_the_guard():
    """Bash does not continue the line, so the rest of the list would not run."""
    broken = _edited(_gated(), 5, lambda line: line + " ", _ordinary_lines)
    with pytest.raises(AssertionError, match="unexpected content in the pytest argument list"):
        _pytest_arguments(broken)


def test_a_second_pytest_command_line_fails_the_guard():
    with pytest.raises(AssertionError, match="more than one"):
        _pytest_arguments(_gated() + "\n" + PYTEST_CALL + "\n  tests/test_x.py\n")


def _missing_files(paths):
    return sorted(p for p in paths if not (ROOT / p).is_file())


def test_every_listed_test_file_exists():
    assert _missing_files(_listed()) == []


def test_a_listed_test_file_that_does_not_exist_is_reported():
    assert _missing_files({"tests/test_does_not_exist_zzz.py"}) == ["tests/test_does_not_exist_zzz.py"]


# --- the script: everything before and after the test list is pinned ------------------

SCRIPT_PREAMBLE = [
    "#!/usr/bin/env bash",
    "# Unit 1 soul-map write-honesty \u2014 PR gate (expand when touching predictions ledger).",
    "set -euo pipefail",
    'ROOT="$(cd "$(dirname "$0")/.." && pwd)"',
    'cd "$ROOT"',
    "export DISABLE_BACKGROUND_SCANS=1",
    "python scripts/check_score_snapshot_seed.py",
    "unset PYTEST_ADDOPTS PYTEST_PLUGINS",
    "rm -f reports/unit1-junit.xml",
]
SCRIPT_COMMAND = "exec " + PYTEST_CALL
SCRIPT_JUNIT = "  --junitxml=reports/unit1-junit.xml \\"
SCRIPT_FORBIDDEN = re.compile(r"\bexit\b|\|\||set\s+\+|\btrap\b|\bsource\b|^\s*\.\s", re.MULTILINE)


def _script_guard(text):
    """The script must be exactly: the pinned preamble, one exec'd pytest call, nothing after."""
    found = SCRIPT_FORBIDDEN.search(text)
    assert found is None, f"forbidden construct in the script: {found.group().strip()!r}"
    lines = text.splitlines()
    n = len(SCRIPT_PREAMBLE)
    assert lines[:n] == SCRIPT_PREAMBLE, f"script preamble differs from the pinned lines: {lines[:n]}"
    assert lines[n:n + 1] == [SCRIPT_COMMAND], (
        f"the pytest call must be exactly {SCRIPT_COMMAND!r} right after the preamble"
    )
    assert lines[n + 1:n + 2] == [SCRIPT_JUNIT], (
        f"the junit line must be exactly {SCRIPT_JUNIT!r} right after the pytest call"
    )
    block = _command_block(text)
    _pytest_arguments(text)
    assert n + len(block) == len(lines), f"lines after the pytest argument list: {lines[n + len(block):]}"


def test_the_real_script_passes_the_pin():
    _script_guard(_gated())


def _inject_forwards_script_args(text: str) -> str:
    """Append "$@" after the last listed test path (bypass attempt must mutate the script)."""
    last_path = None
    for line in _command_block(text)[1:]:
        match = ARGUMENT.match(line)
        if match is not None and match.group(2) is None:
            last_path = match.group(1)
    assert last_path is not None, "no bare test path in pytest argument list"
    needle = f"{last_path}\n"
    repl = f'{last_path} \\\n  "$@"\n'
    broken = text.replace(needle, repl, 1)
    assert broken != text, f"forwards-script-args bypass missed needle {last_path!r}"
    return broken


SCRIPT_BYPASSES = {
    "exit-0-before-pytest": (lambda t: t.replace(SCRIPT_COMMAND + "\n", "exit 0\n" + SCRIPT_COMMAND + "\n", 1), "forbidden"),
    "no-set-euo-pipefail": (lambda t: t.replace("set -euo pipefail\n", "", 1), "preamble"),
    "no-exec": (lambda t: t.replace(SCRIPT_COMMAND, PYTEST_CALL, 1), "exactly"),
    "set-plus-e": (lambda t: t.replace("set -euo pipefail\n", "set -euo pipefail\nset +e\n", 1), "forbidden"),
    "or-true-after-seed-check": (lambda t: t.replace("seed.py\n", "seed.py || true\n", 1).replace("check_score_snapshot_seed.py\n", "check_score_snapshot_seed.py || true\n", 1), "forbidden"),
    "trap": (lambda t: t.replace("set -euo pipefail\n", "set -euo pipefail\ntrap 'exit 0' EXIT\n", 1), "forbidden"),
    "source": (lambda t: t.replace("export DISABLE_BACKGROUND_SCANS=1\n", "source /dev/null\nexport DISABLE_BACKGROUND_SCANS=1\n", 1), "forbidden"),
    "command-after-the-list": (lambda t: t + "echo done\n", "unexpected|lines after"),
    "no-rm-of-stale-junit": (lambda t: t.replace("rm -f reports/unit1-junit.xml\n", "", 1), "preamble"),
    "junit-written-elsewhere": (lambda t: t.replace("--junitxml=reports/unit1-junit.xml", "--junitxml=/dev/null", 1), "junit line"),
    "no-junit-flag": (lambda t: t.replace(SCRIPT_JUNIT + "\n", "", 1), "junit line"),
    "forwards-script-args": (_inject_forwards_script_args, "unexpected content"),
    "no-unset-of-pytest-env": (lambda t: t.replace("unset PYTEST_ADDOPTS PYTEST_PLUGINS\n", "", 1), "preamble"),
    "no-null-config": (lambda t: t.replace(" -c /dev/null", "", 1), "exactly"),
    "second-env-export": (lambda t: t.replace("export DISABLE_BACKGROUND_SCANS=1\n", "export DISABLE_BACKGROUND_SCANS=1\nexport PYTEST_ADDOPTS=--co\n", 1), "preamble"),
}


@pytest.mark.parametrize("change, reason", SCRIPT_BYPASSES.values(), ids=SCRIPT_BYPASSES.keys())
def test_a_script_bypass_fails_the_guard(change, reason):
    broken = change(_gated())
    assert broken != _gated()
    with pytest.raises(AssertionError, match=reason):
        _script_guard(broken)


# --- the workflow: the whole parsed document is pinned --------------------------------

DOCS_ONLY = ["docs/**", "**/*.md"]
EXPECTED_WORKFLOW = {
    "name": "Unit 1 slice",
    "on": {
        "pull_request": {"branches": ["main"], "paths-ignore": DOCS_ONLY},
        "push": {"branches": ["main"], "paths-ignore": DOCS_ONLY},
    },
    "permissions": {"contents": "read"},
    "jobs": {
        "unit1-slice": {
            "name": "unit1-slice",
            "runs-on": "ubuntu-latest",
            "timeout-minutes": 10,
            "steps": [
                {"uses": "actions/checkout@v4"},
                {
                    "name": "Set up Python 3.12",
                    "uses": "actions/setup-python@v5",
                    "with": {"python-version": "3.12", "cache": "pip"},
                },
                {
                    "name": "Install dependencies",
                    "run": "pip install -r requirements.txt\npip install pytest httpx pyyaml\n",
                },
                {
                    "name": "Unit 1 predictions and soul-map slice",
                    "env": {"DISABLE_BACKGROUND_SCANS": "1"},
                    "run": "bash scripts/gated_unit1_pytest.sh\n",
                },
                {
                    "name": "Unit 1 test count",
                    "run": "python -P scripts/check_unit1_count.py reports/unit1-junit.xml",
                },
            ],
        }
    },
}


def _workflow_guard(workflow):
    """Parse the workflow as YAML and require the exact pinned document.

    The job is the checkout, setup-python, the dependency install, one call to the
    pinned script and the count check on the junit file it writes. Parsing resolves quoting, flow style, anchors and aliases, so any
    added key, step, shell, defaults, env or inline command changes the parsed value.
    """
    doc = yaml.safe_load(workflow)
    assert isinstance(doc, dict), "the workflow is not a mapping"
    if True in doc:  # YAML 1.1 reads the bare key `on` as True
        doc["on"] = doc.pop(True)
    assert "defaults" not in doc, "workflow-level defaults can swap the shell"
    jobs = doc.get("jobs")
    assert isinstance(jobs, dict) and set(jobs) == {"unit1-slice"}, "the only job must be unit1-slice"
    job = jobs["unit1-slice"]
    assert "defaults" not in job, "job-level defaults can swap the shell"
    assert all("shell" not in step for step in job["steps"]), "a step overrides the shell"
    assert doc == EXPECTED_WORKFLOW


def test_the_real_workflow_is_the_pinned_job():
    _workflow_guard(_workflow())


def test_a_flow_style_spelling_of_the_same_workflow_passes_the_guard():
    _workflow_guard(yaml.safe_dump(yaml.safe_load(_workflow()), default_flow_style=True))


@pytest.mark.parametrize(
    "old, new",
    [
        ("pull_request:\n    branches: [main]", "pull_request:\n    branches: [dev]"),
        ("push:\n    branches: [main]", "push:\n    branches: [release]"),
        ('      - "**/*.md"\n', '      - "**/*.md"   # trailing comment\n      - "tests/**"\n'),
        ("    steps:\n", "    if: false\n    steps:\n"),
        ("      - uses: actions/checkout@v4\n", "      - if: false\n        uses: actions/checkout@v4\n"),
        ("      - name: Unit 1 predictions and soul-map slice\n", "      - name: Unit 1 predictions and soul-map slice\n        continue-on-error: true\n"),
        ("    timeout-minutes: 10\n", "    timeout-minutes: 10\n    continue-on-error: true\n"),
        ('          DISABLE_BACKGROUND_SCANS: "1"\n', '          DISABLE_BACKGROUND_SCANS: "1"\n          PYTEST_ADDOPTS: --co\n'),
        ("permissions:\n", 'env:\n  PYTEST_ADDOPTS: "-k nothing"\n\npermissions:\n'),
        ("bash scripts/gated_unit1_pytest.sh", "bash scripts/gated_unit1_pytest.sh || true"),
        ("python -P scripts/check_unit1_count.py reports/unit1-junit.xml", "python -P scripts/check_unit1_count.py reports/unit1-junit.xml || true"),
        ("python -P scripts/check_unit1_count.py reports/unit1-junit.xml", "python -P scripts/check_unit1_count.py /dev/null"),
        ("      - name: Unit 1 test count\n", "      - name: Unit 1 test count\n        if: false\n"),
        ("      - name: Unit 1 test count\n", "      - name: Unit 1 test count\n        continue-on-error: true\n"),
        ("pip install pytest httpx pyyaml", "pip install pytest httpx"),
        ("python -P scripts/check_unit1_count.py", "python scripts/check_unit1_count.py"),
    ],
    ids=[
        "pr-branches", "push-branches",
        "trailing-comment-extra-ignore", "job-if-false", "step-if-false",
        "step-continue-on-error", "job-continue-on-error",
        "step-pytest-addopts", "workflow-pytest-addopts",
        "script-or-true", "count-step-or-true",
        "count-step-wrong-file", "count-step-if-false", "count-step-continue-on-error",
        "pyyaml-not-installed", "count-step-without-dash-p",
    ],
)
def test_a_workflow_edit_that_can_disable_the_gate_fails_the_guard(old, new):
    broken = _workflow().replace(old, new, 1)
    assert broken != _workflow()
    with pytest.raises(AssertionError):
        _workflow_guard(broken)


@pytest.mark.parametrize(
    "old, new",
    [
        ('      - "docs/**"\n', "      - docs/**   # docs\n"),
        ('      - "**/*.md"\n', "      - '**/*.md'\n"),
    ],
    ids=["unquoted-with-comment", "single-quoted"],
)
def test_a_harmless_yaml_spelling_of_the_same_allowlist_passes_the_guard(old, new):
    broken = _workflow().replace(old, new, 1)
    assert broken != _workflow()
    _workflow_guard(broken)


def _mutated_workflow(change):
    doc = yaml.safe_load(_workflow())
    change(doc)
    return yaml.safe_dump(doc, sort_keys=False)


def _last_step(doc):
    """The step that runs the gate script (the count check follows it)."""
    return doc["jobs"]["unit1-slice"]["steps"][-2]


def _prefix_run(prefix, suffix=""):
    def change(doc):
        step = _last_step(doc)
        step["run"] = prefix + step["run"] + suffix
    return change


def _set_job_key(key, value):
    def change(doc):
        doc["jobs"]["unit1-slice"][key] = value
    return change


SHELL_TRUE = {"run": {"shell": "true {0}"}}
WORKFLOW_BYPASSES = {
    "exit-0-before-the-script": (_prefix_run("exit 0\n"), "assert"),
    "if-false-wrapper": (_prefix_run("if false; then\n", "\nfi\n"), "assert"),
    "set-off-errexit-then-true": (_prefix_run("set +o errexit\ntrue\n"), "assert"),
    "workflow-defaults-shell": (lambda doc: doc.update(defaults=SHELL_TRUE), "workflow-level defaults"),
    "job-defaults-shell": (_set_job_key("defaults", SHELL_TRUE), "job-level defaults"),
    "step-shell": (lambda doc: _last_step(doc).update(shell="true {0}"), "overrides the shell"),
    "count-step-removed": (lambda doc: doc["jobs"]["unit1-slice"]["steps"].pop(), "assert"),
    "earlier-step-writes-pytest-addopts": (
        lambda doc: doc["jobs"]["unit1-slice"]["steps"].insert(
            0, {"run": 'echo "PYTEST_ADDOPTS=--co" >> "$GITHUB_ENV"'}
        ),
        "assert",
    ),
}


@pytest.mark.parametrize("change, reason", WORKFLOW_BYPASSES.values(), ids=WORKFLOW_BYPASSES.keys())
def test_a_workflow_bypass_fails_the_guard(change, reason):
    broken = _mutated_workflow(change)
    assert broken != _mutated_workflow(lambda doc: None)
    with pytest.raises(AssertionError, match=reason):
        _workflow_guard(broken)


def test_the_real_files_pass_the_strict_command_shape():
    _pytest_arguments(_gated())


def test_a_node_id_is_allowed_only_on_the_paths_the_script_narrows_on_purpose():
    narrowed = [
        line for line in _gated().split("\n") if ARGUMENT.match(line) and ARGUMENT.match(line).group(2)
    ]
    assert all(ARGUMENT.match(line).group(1) in GATED_ONLY for line in narrowed)


# --- pytest configuration cannot change what runs -------------------------------------

PYTEST_STEERING = re.compile(r"addopts|collect_ignore|pytest_collection_modifyitems|pytest_plugins")


# The gate runs pytest with -c /dev/null, so pytest.ini, pyproject.toml and the like
# cannot steer it. A conftest.py still loads, so this reads only the root and tests/
# conftest files, as an early warning. A string search cannot cover every hook (a
# pytest_pyfunc_call that skips test bodies passes it): scripts/check_unit1_count.py
# counts what ran from the junit file, and conftest hooks are left to PR review.
def test_no_pytest_config_or_conftest_steers_collection():
    candidates = [ROOT / "conftest.py"]
    candidates += sorted((ROOT / "tests").rglob("conftest.py"))
    steering = {
        str(p.relative_to(ROOT)): PYTEST_STEERING.findall(p.read_text(encoding="utf-8"))
        for p in candidates
        if p.is_file()
    }
    assert {k: v for k, v in steering.items() if v} == {}


# --- the count check: what actually ran is counted outside pytest ---------------------

CHECKER = ROOT / "scripts/check_unit1_count.py"
CHECKER_SHA256 = "b600c710d062fae442289caf235d999ff27a1cd4b74741376c48e72b42f3f2ed"
COUNT_STEP = {"name": "Unit 1 test count", "run": "python -P scripts/check_unit1_count.py reports/unit1-junit.xml"}


def test_the_count_step_is_the_last_step_of_the_job():
    assert yaml.safe_load(_workflow())["jobs"]["unit1-slice"]["steps"][-1] == COUNT_STEP


def test_the_checker_is_the_pinned_file():
    """Lowering MIN_PASSED or weakening a check changes the hash: that edit is visible in review."""
    import hashlib

    text = CHECKER.read_text(encoding="utf-8")
    assert "MIN_PASSED = 1009\n" in text
    assert hashlib.sha256(CHECKER.read_bytes()).hexdigest() == CHECKER_SHA256
