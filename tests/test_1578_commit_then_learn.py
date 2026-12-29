import fcntl
import glob
import json
import os
import threading

import pytest

from internal.council import price_reference
from internal.council import learning_effects
from internal.learning import predictions_store, pump_calibration, pump_lead_recover


def _pump_ledger(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [{
            "id": "pump-1", "netuid": 1, "status": "pending",
            "resolve_at": "2026-01-01T00:00:00Z", "horizon_type": "hour",
        }],
        "resolved": [], "stats": {},
    }))
    monkeypatch.setattr(
        pump_lead_recover, "is_pump_desk_claim", lambda row: row.get("id") == "pump-1"
    )
    monkeypatch.setattr(price_reference, "_load_cache", lambda *_a, **_kw: {})
    monkeypatch.setattr(pump_lead_recover, "update_pump_horizon_outcomes", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        pump_lead_recover, "grade_pump_lead_at_resolve_candle",
        lambda row, **_kw: {
            **row, "status": "resolved", "correct": True, "outcome": "hit",
            "resolved_at": "2026-01-01T01:00:00Z",
        },
    )
    return path


def test_pump_refused_commit_does_not_calibrate(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    before = path.read_bytes()
    calls = []
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: calls.append(1))
    real_replace = os.replace

    def replace(src, dst):
        if str(dst) == str(path):
            raise OSError("injected ledger failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    try:
        result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    except OSError:
        result = {"ok": False}
    assert calls == []
    assert result["ok"] is False
    assert path.read_bytes() == before


def test_pump_retry_after_refused_commit_calibrates_once(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: calls.append(1))
    real_replace = os.replace

    def replace(src, dst):
        if str(dst) == str(path):
            raise OSError("injected ledger failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    try:
        pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    except OSError:
        pass
    monkeypatch.setattr(os, "replace", real_replace)
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert result["ok"] is True
    assert calls == [1]
    assert json.loads(path.read_text())["resolved"][0]["learning"]["state"] == "applied"


def test_pump_pending_learning_recovers_after_commit_crash(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: calls.append(1))
    real_commit = predictions_store._committed

    def crash_after_commit(fn, **kwargs):
        result = real_commit(fn, **kwargs)
        if any(row.get("learning", {}).get("state") == "pending" for row in json.loads(path.read_text())["resolved"]):
            raise SystemExit("crash after ledger commit")
        return result

    monkeypatch.setattr(predictions_store, "_committed", crash_after_commit)
    with pytest.raises(SystemExit):
        pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert calls == []
    monkeypatch.setattr(predictions_store, "_committed", real_commit)
    pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert calls == [1]
    row = json.loads(path.read_text())["resolved"][0]
    assert row["learning"]["state"] == "applied"


def test_pump_crash_during_calibration_is_not_repeated(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    calls = []

    def crash(**_kw):
        calls.append(1)
        raise SystemExit("crash during calibration")

    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", crash)
    with pytest.raises(SystemExit):
        pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: calls.append(1))
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert calls == [1]
    row = json.loads(path.read_text())["resolved"][0]
    assert row["learning"]["state"] == "indeterminate"
    assert result["learning_indeterminate"] == 1
    later = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert later["ok"] is True
    assert later["learning_indeterminate"] == 0
    assert later["learning_indeterminate_historic"] == 1


def test_concurrent_pump_reconcile_does_not_steal_live_claim(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    calls = []
    errors = []

    def calibrate(**_kw):
        calls.append(1)
        entered.set()
        assert release.wait(5)

    def recover():
        try:
            pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", calibrate)
    first = threading.Thread(target=recover)
    second = threading.Thread(target=recover)
    first.start()
    assert entered.wait(5)
    second.start()
    second.join(2)
    second_finished = not second.is_alive()
    release.set()
    first.join(5)
    second.join(5)
    assert second_finished
    assert not errors
    assert calls == [1]


def test_stale_learning_owner_cannot_finish_replacement_claim(tmp_path):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [],
        "resolved": [{
            "id": "pump-1",
            "learning": {
                "key": "learning-key", "kind": "pump", "state": "claimed",
                "owner": {"boot_id": "new-boot", "cycle_run_id": "new-cycle"},
                "done": [], "warnings": [],
            },
        }],
        "stats": {},
    }))

    result = learning_effects._change_learning(
        str(path), "learning-key",
        lambda item: item.get("state") == "claimed" and item.get("owner") == {
            "boot_id": "old-boot", "cycle_run_id": "old-cycle",
        },
        lambda item: item.update(state="applied"),
    )
    assert result.outcome is predictions_store.PersistOutcome.REFUSED
    assert json.loads(path.read_text())["resolved"][0]["learning"]["state"] == "claimed"


def test_worker_replaced_while_effect_runs_cannot_mark_new_owner_applied(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: None)
    original_change = learning_effects._change_learning
    calls = 0

    def replace_owner_before_finish(ledger_path, key, expected, change):
        nonlocal calls
        calls += 1
        if calls == 2:
            def replace(data, _raw):
                data["resolved"][0]["learning"]["owner"] = {
                    "boot_id": "replacement-boot", "cycle_run_id": "replacement-cycle",
                }
                return data, [key], []
            predictions_store.mutate_predictions(
                replace, path=ledger_path, caller="test-replace-owner", trigger="race",
            )
        return original_change(ledger_path, key, expected, change)

    monkeypatch.setattr(learning_effects, "_change_learning", replace_owner_before_finish)
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    row = json.loads(path.read_text())["resolved"][0]
    assert row["learning"]["state"] == "claimed"
    assert row["learning"]["owner"]["boot_id"] == "replacement-boot"
    assert result["learning_failed"] == 1


def test_pump_learning_leaves_no_per_key_lock_sidecars(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: None)
    pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert glob.glob(f"{path}.learning-*") == []


def test_historic_indeterminate_does_not_lock_recovery_forever(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    calls = []

    def crash(**_kw):
        calls.append(1)
        raise SystemExit("crash during calibration")

    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", crash)
    with pytest.raises(SystemExit):
        pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: calls.append(1))
    pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    later = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert calls == [1]
    assert later["ok"] is True
    assert later["learning_indeterminate_historic"] == 1


def test_persist_refused_preserves_learning_before_indeterminate_count(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [{
            "id": "pump-2", "netuid": 1, "status": "pending",
            "resolve_at": "2026-01-01T00:00:00Z", "horizon_type": "hour",
        }],
        "resolved": [{
            "id": "pump-1", "netuid": 1, "status": "resolved", "outcome": "hit", "correct": True,
            "learning": {
                "key": "k1", "kind": "pump", "state": "claimed",
                "owner": {"boot_id": "dead-boot", "cycle_run_id": "old"},
                "done": [], "warnings": [],
            },
        }],
        "stats": {},
    }))
    monkeypatch.setattr(pump_lead_recover, "is_pump_desk_claim", lambda row: row.get("id") == "pump-2")
    monkeypatch.setattr(price_reference, "_load_cache", lambda *_a, **_kw: {})
    monkeypatch.setattr(pump_lead_recover, "update_pump_horizon_outcomes", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        pump_lead_recover, "grade_pump_lead_at_resolve_candle",
        lambda row, **_kw: {
            **row, "status": "resolved", "correct": True, "outcome": "hit",
            "resolved_at": "2026-01-01T01:00:00Z",
        },
    )
    monkeypatch.setattr(
        predictions_store, "merge_ledger_changes",
        lambda *_a, **_kw: predictions_store.PersistResult(
            predictions_store.PersistOutcome.REFUSED, predictions_store.PersistReason.LOCK_TIMEOUT
        ),
    )

    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)

    assert result["ok"] is False
    assert result["reason"] == "persist_refused"
    assert result["learning_indeterminate"] == 1
    assert result["learning_indeterminate_historic"] == 0


def test_learning_reconcile_failed_preserves_learning_before_indeterminate_count(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [],
        "resolved": [{
            "id": "pump-1", "netuid": 1, "status": "resolved", "outcome": "hit", "correct": True,
            "learning": {
                "key": "k1", "kind": "pump", "state": "claimed",
                "owner": {"boot_id": "dead-boot", "cycle_run_id": "old"},
                "done": [], "warnings": [],
            },
        }],
        "stats": {},
    }))
    monkeypatch.setattr(price_reference, "_load_cache", lambda *_a, **_kw: {})
    monkeypatch.setattr(pump_lead_recover, "update_pump_horizon_outcomes", lambda *_a, **_kw: 0)
    real_reconcile = learning_effects.reconcile_pump_learning
    calls = 0

    def fail_second(p, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("disk disappeared after commit")
        return real_reconcile(p, **kwargs)

    monkeypatch.setattr(learning_effects, "reconcile_pump_learning", fail_second)

    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)

    assert result["ok"] is False
    assert result["reason"] == "learning_reconcile_failed"
    assert result["learning_indeterminate"] == 1


def test_ledger_unreadable_preserves_learning_before_indeterminate_count(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}))
    monkeypatch.setattr(
        learning_effects, "reconcile_pump_learning",
        lambda *_a, **_kw: {
            "applied": 0, "recovered": 0, "indeterminate": 1,
            "indeterminate_historic": 0, "failed": 0, "busy": 0,
        },
    )

    def unreadable(*_a, **_kw):
        raise predictions_store.PredictionsLedgerUnreadable("gone")

    monkeypatch.setattr(predictions_store, "load_predictions", unreadable)

    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)

    assert result["ok"] is False
    assert result["reason"] == "ledger_unreadable"
    assert result["learning_indeterminate"] == 1


def _leave_pending_learning_row(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", lambda **_kw: None)
    real_commit = predictions_store._committed

    def crash_after_commit(fn, **kwargs):
        result = real_commit(fn, **kwargs)
        if any(row.get("learning", {}).get("state") == "pending" for row in json.loads(path.read_text())["resolved"]):
            raise SystemExit("crash after ledger commit")
        return result

    monkeypatch.setattr(predictions_store, "_committed", crash_after_commit)
    with pytest.raises(SystemExit):
        pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    monkeypatch.setattr(predictions_store, "_committed", real_commit)
    assert json.loads(path.read_text())["resolved"][0]["learning"]["state"] == "pending"
    return path


def _refused():
    return predictions_store.PersistResult(
        predictions_store.PersistOutcome.REFUSED, predictions_store.PersistReason.LOCK_TIMEOUT
    )


def test_busy_row_is_counted_once_per_call(tmp_path, monkeypatch):
    path = _leave_pending_learning_row(tmp_path, monkeypatch)
    with open(f"{path}.learning.lock", "a+") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
        finally:
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    assert result["ok"] is False
    assert result["learning_busy"] == 1


def test_failed_row_is_counted_once_per_call(tmp_path, monkeypatch):
    path = _leave_pending_learning_row(tmp_path, monkeypatch)
    monkeypatch.setattr(learning_effects, "_change_learning", lambda *_a, **_kw: _refused())
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert result["ok"] is False
    assert result["learning_failed"] == 1


def test_transient_before_failure_recovered_in_after_is_not_failed(tmp_path, monkeypatch):
    path = _leave_pending_learning_row(tmp_path, monkeypatch)
    real_change = learning_effects._change_learning
    calls = 0

    def flaky(*args, **kwargs):
        nonlocal calls
        calls += 1
        return _refused() if calls == 1 else real_change(*args, **kwargs)

    monkeypatch.setattr(learning_effects, "_change_learning", flaky)
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert json.loads(path.read_text())["resolved"][0]["learning"]["state"] == "applied"
    assert result["learning_applied"] == 1
    assert result["learning_failed"] == 0
    assert result["ok"] is True


def test_new_indeterminate_in_before_is_not_also_historic(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [],
        "resolved": [{
            "id": "pump-1", "netuid": 1, "status": "resolved", "outcome": "hit", "correct": True,
            "learning": {
                "key": "k1", "kind": "pump", "state": "claimed",
                "owner": {"boot_id": "dead-boot", "cycle_run_id": "old"},
                "done": [], "warnings": [],
            },
        }],
        "stats": {},
    }))
    monkeypatch.setattr(price_reference, "_load_cache", lambda *_a, **_kw: {})
    monkeypatch.setattr(pump_lead_recover, "update_pump_horizon_outcomes", lambda *_a, **_kw: 0)
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert result["learning_indeterminate"] == 1
    assert result["learning_indeterminate_historic"] == 0


def test_new_and_preexisting_indeterminate_counted_across_two_calls(tmp_path, monkeypatch):
    def row(row_id, key, state):
        return {
            "id": row_id, "netuid": 1, "status": "resolved", "outcome": "hit", "correct": True,
            "learning": {
                "key": key, "kind": "pump", "state": state,
                "owner": {"boot_id": "dead-boot", "cycle_run_id": "old"},
                "done": [], "warnings": [],
            },
        }

    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({
        "predictions": [],
        "resolved": [row("pump-1", "k1", "indeterminate"), row("pump-2", "k2", "claimed")],
        "stats": {},
    }))
    monkeypatch.setattr(price_reference, "_load_cache", lambda *_a, **_kw: {})
    monkeypatch.setattr(pump_lead_recover, "update_pump_horizon_outcomes", lambda *_a, **_kw: 0)
    first = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert first["learning_indeterminate"] == 1
    assert first["learning_indeterminate_historic"] == 1
    second = pump_lead_recover.recover_overdue_pump_leads(path=str(path), hydrate=False)
    assert second["learning_indeterminate"] == 0
    assert second["learning_indeterminate_historic"] == 2
    assert second["ok"] is True


def test_dry_run_ledger_unreadable_reports_no_learning_counts(tmp_path, monkeypatch):
    path = tmp_path / "predictions.json"
    path.write_text(json.dumps({"predictions": [], "resolved": [], "stats": {}}))

    def unreadable(*_a, **_kw):
        raise predictions_store.PredictionsLedgerUnreadable("gone")

    monkeypatch.setattr(predictions_store, "load_predictions", unreadable)
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), dry_run=True, hydrate=False)
    assert result["reason"] == "ledger_unreadable"
    assert [k for k in result if k.startswith("learning_")] == []


def test_dry_run_clean_ledger_characterisation_omits_learning_counts(tmp_path, monkeypatch):
    path = _pump_ledger(tmp_path, monkeypatch)
    result = pump_lead_recover.recover_overdue_pump_leads(path=str(path), dry_run=True, hydrate=False)
    assert result["ok"] is True
    assert [k for k in result if k.startswith("learning_")] == []
