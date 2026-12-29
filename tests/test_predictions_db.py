"""The row store behind predictions_store (#1538): boot import, rollback and every way a save can stop."""

import json
import os
import subprocess
import sys

import pytest

from internal.council.resolver import _compute_stats
from internal.learning import predictions_db, predictions_store as store

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_boot = predictions_db.import_if_changed


def _row(pred_id, **extra):
    return {"id": pred_id, "netuid": 1, "horizon_type": "hour", "status": "pending",
            "created_at": "2026-01-01T00:00:00Z", **extra}


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [_row("a")],
        "resolved": [_row("b", status="resolved", outcome="hit", correct=True)],
        "epoch_history": [{"reset_request_id": "r"}],
    }))
    _boot(str(path))
    return path


def _ids(data):
    return [[row["id"] for row in data[bucket]] for bucket in ("predictions", "resolved")]


def _in_new_process(code, ledger, *args):
    """No conftest there, so the store behaves as it does in production."""
    return subprocess.run(
        [sys.executable, "-c", code, str(ledger), *args], cwd=ROOT, capture_output=True, text=True, timeout=60,
        env={**os.environ, "PYTHONPATH": ROOT},
    )


_READ = """
import json, sys
from internal.learning import predictions_db, predictions_store as store
if sys.argv[2:] == ["boot"]:
    try:
        predictions_db.import_if_changed(sys.argv[1])
    except ValueError:
        pass
data = store.load_predictions(path=sys.argv[1], fail_closed=True)
print(json.dumps([[row["id"] for row in data[b]] for b in ("predictions", "resolved")] + [data.get("epoch_history")]))
"""


def _read(ledger, *args):
    done = _in_new_process(_READ, ledger, *args)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_boot_import_keeps_rows_and_metadata_and_runs_once(ledger):
    assert _read(ledger) == [["a"], ["b"], [{"reset_request_id": "r"}]]
    assert _boot(str(ledger)) is False
    store.append_prediction_result(_row("new", netuid=2), path=str(ledger))
    assert _boot(str(ledger)) is False, "a file this store wrote is not news"


@pytest.mark.parametrize("script", ["fly_web_entrypoint.sh", "fly_worker_entrypoint.sh"])
def test_every_entrypoint_imports_before_the_server_starts(script, tmp_path):
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\necho "$1" >> {tmp_path}/calls\n')
    python.chmod(0o755)
    subprocess.run(
        ["sh", f"scripts/{script}"], cwd=ROOT, check=True, capture_output=True, timeout=30,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "ENABLE_INLINE_WORKER": "0"},
    )
    assert (tmp_path / "calls").read_text().split() == [
        "scripts/import_predictions_once.py", "scripts/run_web_with_guard.py",
    ]


def test_rollback_then_roll_forward_takes_what_the_old_release_wrote(ledger):
    store.append_prediction_result(_row("new", netuid=2), path=str(ledger))
    old_release = json.loads(ledger.read_text())
    assert _ids(old_release) == [["a", "new"], ["b"]], "the old release must see every row"
    old_release["resolved"].append(old_release["predictions"].pop(0))
    old_release["predictions"].append(_row("old", netuid=3))
    ledger.write_text(json.dumps(old_release, indent=2))

    assert _read(ledger, "boot")[:2] == [["new", "old"], ["b", "a"]]


_APPEND = """
import sys
from internal.learning import predictions_store as store
print(store.append_prediction_result({"id": "next", "netuid": 9, "status": "pending"}, path=sys.argv[1]).outcome.name)
"""


@pytest.mark.parametrize("imported_before", [True, False])
def test_save_without_a_boot_import_keeps_what_another_release_wrote(ledger, imported_before):
    """The import failed at boot, or the worker was restarted alone after a save died past the swap."""
    if imported_before:
        newer = json.loads(ledger.read_text())
        newer["predictions"].append(_row("newer", netuid=3))
        ledger.write_text(json.dumps(newer))
    else:
        (ledger.parent / "fresh").mkdir()
        ledger = ledger.rename(ledger.parent / "fresh" / ledger.name)
    done = _in_new_process(_APPEND, ledger)
    assert done.stdout.split() == ["APPLIED"], done.stderr
    kept = ["a", "newer", "next"] if imported_before else ["a", "next"]
    assert _ids(json.loads(ledger.read_text())) == [kept, ["b"]]
    assert _read(ledger)[:2] == [kept, ["b"]]


@pytest.mark.parametrize("bad", ["{broken", "[]", "null", "[1]", '""'])
def test_save_refuses_to_replace_a_broken_file(ledger, bad):
    good = ledger.read_text()
    ledger.write_text(bad)
    done = _in_new_process(_APPEND, ledger)
    assert done.stdout.split() == ["REFUSED"], done.stderr
    assert ledger.read_text() == bad
    ledger.write_text(good)
    assert _read(ledger)[:2] == [["a"], ["b"]]


def test_save_after_the_store_lost_its_rows_takes_them_from_the_file(ledger):
    store.append_prediction_result(_row("new", netuid=2), path=str(ledger))
    with predictions_db.write_conn(predictions_db.db_path(str(ledger))) as conn:
        conn.execute("DELETE FROM ledger_rows")
        conn.execute("DELETE FROM ledger_meta")
    store.append_prediction_result(_row("next", netuid=3), path=str(ledger))
    assert _ids(json.loads(ledger.read_text())) == [["a", "new", "next"], ["b"]]


def test_repeated_saves_do_not_read_the_file_again(ledger, monkeypatch):
    store.append_prediction_result(_row("new", netuid=2), path=str(ledger))
    monkeypatch.setattr(predictions_db, "_sha", lambda _path: pytest.fail("hashed a file it wrote itself"))
    assert store.append_prediction_result(_row("next", netuid=3), path=str(ledger)).committed_keys == ("next",)


@pytest.mark.parametrize("stored,asked", [("9", 9), (9, "9"), ("9", "9"), (9.0, 9)])
def test_a_subnet_number_matches_in_any_type(ledger, stored, asked):
    store.append_prediction_result(_row("first", netuid=stored), path=str(ledger))
    assert _ids(store.load_predictions(path=str(ledger), where="netuid=?", args=(asked,))) == [["first"], []]
    assert store.append_prediction_result(_row("again", netuid=asked), path=str(ledger)).committed_keys == ()


def test_missing_or_broken_file_keeps_the_rows(ledger):
    ledger.write_text("{broken")
    assert _read(ledger, "boot")[:2] == [["a"], ["b"]]
    ledger.unlink()
    assert _read(ledger, "boot")[:2] == [["a"], ["b"]]


def test_file_that_was_never_imported_refuses_reads_and_writes(tmp_path):
    ledger = tmp_path / "predictions.json"
    ledger.write_text("{broken")
    done = _in_new_process("""
import sys
from internal.learning import predictions_store as store
print(store.append_prediction_result({"id": "x", "netuid": 1}, path=sys.argv[1]).outcome.name)
try:
    store.load_predictions(path=sys.argv[1], fail_closed=True)
except store.PredictionsLedgerUnreadable:
    print("unreadable")
""", ledger)
    assert done.stdout.split() == ["REFUSED", "unreadable"], done.stderr
    assert ledger.read_text() == "{broken"


def test_row_without_a_key_is_stored_unchanged(tmp_path):
    ledger = tmp_path / "predictions.json"
    nameless = {"netuid": 7, "phase_at_prediction": "MARKUP"}
    ledger.write_text(json.dumps({"predictions": [nameless], "resolved": []}))
    store.append_prediction_result(_row("a"), path=str(ledger))
    assert json.loads(ledger.read_text())["predictions"][0] == nameless


@pytest.mark.parametrize("stop_at,saved", [
    ("open", False), ("fsync", False), ("replace", False), ("_fsync_dir", True),
])
def test_killed_save_leaves_the_whole_change_or_none_of_it(ledger, stop_at, saved):
    """The process dies right before each step of a save. The next boot must agree with the file."""
    done = _in_new_process("""
import builtins, os, sys
from internal.learning import predictions_db, predictions_store as store
path, stop = sys.argv[1:]
real_write_json = predictions_db._write_json
def die(*_a, **_k):
    os._exit(9)
def write_json(conn, ledger_path):
    if stop == "open":
        die()
    if stop in ("fsync", "replace"):
        setattr(os, stop, die)
    real_write_json(conn, ledger_path)
predictions_db._write_json = write_json
if stop == "_fsync_dir":
    predictions_db._fsync_dir = die
store.append_prediction_result({"id": "new", "netuid": 2, "status": "pending"}, path=path)
""", ledger, stop_at)
    assert done.returncode == 9, done.stderr
    expected = [["a", "new"] if saved else ["a"], ["b"]]
    assert _ids(json.loads(ledger.read_text())) == expected
    assert _read(ledger, "boot")[:2] == expected


def _disk_error(*_args):
    raise OSError("disk")


def test_commit_failure_after_the_file_swap_puts_the_old_file_back(ledger, monkeypatch):
    before = ledger.read_text()
    monkeypatch.setattr(predictions_db, "_fsync_dir", _disk_error)
    result = store.append_prediction_result(_row("new", netuid=2), path=str(ledger))
    assert result.outcome is store.PersistOutcome.FAILED
    assert ledger.read_text() == before
    monkeypatch.undo()
    assert _read(ledger, "boot")[:2] == [["a"], ["b"]], "a later boot must not bring the failed row back"

    assert store.append_prediction_result(_row("new", netuid=2), path=str(ledger)).committed_keys == ("new",)
    assert _read(ledger, "boot")[:2] == [["a", "new"], ["b"]]


def test_commit_failure_with_a_failed_restore_is_uncertain(ledger, monkeypatch):
    def fail_and_break_replace(path):
        monkeypatch.setattr(os, "replace", _disk_error)
        _disk_error(path)

    monkeypatch.setattr(predictions_db, "_fsync_dir", fail_and_break_replace)
    result = store.append_prediction_result(_row("new", netuid=2), path=str(ledger))
    assert result.outcome is store.PersistOutcome.INDETERMINATE


def test_change_free_commit_leaves_the_file_alone(ledger, monkeypatch):
    monkeypatch.setattr(predictions_db, "_write_json", lambda *_a: pytest.fail("rewrote the file"))
    data = store.load_open_work(str(ledger))
    result = store.merge_ledger_changes(data, data, path=str(ledger), caller="t", trigger="t")
    assert result.outcome is store.PersistOutcome.APPLIED and result.committed_keys == ()


def test_open_work_leaves_graded_rows_out(ledger):
    assert _ids(store.load_open_work(str(ledger))) == [["a"], []]


def test_stats_projection_holds_every_field_the_stats_read():
    seen = set()

    class Row(dict):
        def get(self, key, default=None):
            seen.add(key)
            return super().get(key, default)

        def __getitem__(self, key):
            seen.add(key)
            return super().__getitem__(key)

    for stats_fn in (_compute_stats, store.update_stats):
        for outcome in ("hit", "miss", "expired", "ungradeable", "duplicate"):
            for source in ("council", "pump_lead"):
                for shadow in (False, True):
                    row = Row(id="x", outcome=outcome, correct=outcome == "hit", pick_source=source, shadow=shadow,
                              reference_price=1.0, resolved_price=2.0)
                    stats_fn({"predictions": [row], "resolved": [row], "stats": {}})
    assert seen <= set(store.STATS_FIELDS), seen - set(store.STATS_FIELDS)
