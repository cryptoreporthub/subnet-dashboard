"""PR #1604 round 3 (Gemini reply 7450393840): receipt authority, retry guard and lock-timeout fixes."""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios, tracker, weights as judge_weights
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")
NAMES = ("oracle", "echo", "pulse")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text(json.dumps({n: {"open_positions": [], "closed_positions": [{"id": "r1", "netuid": 7}]} for n in NAMES}))
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(book))
    ledger = tmp_path / "predictions.json"
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(resolver, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(prediction_trace, "record_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(trail_events, "emit_prediction_resolved", lambda *_a, **_k: None)
    monkeypatch.setattr(pick_history, "finalize_from_prediction", lambda *_a, **_k: None)
    return ledger


def _row(**extra):
    row = {
        "id": "r1", "netuid": 7, "status": "resolved", "outcome": "hit", "correct": True,
        "actual_pct": 3.0, "resolved_price": 103.0, "resolved_at": "2026-07-01T12:00:00Z",
        "reference_price": 100.0, "predicted_pct": 5.0, "direction": "up", "expert": "quant",
        "learning_effects": {"pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": True},
    }
    row.update(extra)
    return row


class _Judge:
    """Closes its position on the first call only; later calls see it already closed."""

    def __init__(self, name, closes_left=0):
        self.name = name
        self.closes_left = closes_left

    def close_position(self, _prediction, actual_pct, outcome):
        if self.closes_left:
            self.closes_left -= 1
            return {"pnl_pct": 1.0}
        return None

    def record_postmortem(self, *_a, **_k):
        return None


def _wire(monkeypatch, closes_left=0):
    monkeypatch.setattr(tracker, "all_judges", lambda: [_Judge(n, closes_left) for n in NAMES])


def _record_nudges(monkeypatch):
    calls = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: calls.append(name) or 1.0)
    return calls


def test_sweep1_unreadable_open_check_never_nudges_or_receipts(monkeypatch):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)
    monkeypatch.setattr(portfolios, "holds_closed", lambda j, *a, **kw: j == "oracle")

    def open_check(j, *a, **kw):
        if j == "oracle":
            raise portfolios.PortfolioLockTimeout("busy")
        return False

    monkeypatch.setattr(portfolios, "holds_open", open_check)

    summary = tracker.on_prediction_resolved(_row(), apply_judge_nudge=True, retry_nudge=("oracle",))

    assert nudged == []
    assert summary["portfolios_unobservable"] is True
    assert not expired_recovery.has_effect_receipt(KEY, "judge_nudge:oracle")


def test_sweep5_one_book_snapshot_per_judge(monkeypatch):
    _record_nudges(monkeypatch)
    _wire(monkeypatch)
    reads = []
    real = portfolios.observe_portfolios
    monkeypatch.setattr(portfolios, "observe_portfolios", lambda: reads.append(1) or real())

    tracker.on_prediction_resolved(_row(), apply_judge_nudge=True)

    assert len(reads) == len(NAMES)


def test_sweep5_closed_position_read_timeout_is_unobservable_not_a_nudge_failure(monkeypatch):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)

    def busy(*_a, **_k):
        raise portfolios.PortfolioLockTimeout("busy")

    monkeypatch.setattr(portfolios, "closed_position_for_prediction", busy)

    summary = tracker.on_prediction_resolved(_row(), apply_judge_nudge=True)

    assert nudged == []
    assert summary["portfolios_unobservable"] is True
    assert "judge_nudge_failed" not in summary


def _write(ledger, row):
    ledger.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))


@pytest.mark.parametrize("band_fields", [{"band": "noise"}, {"band": "near_hit", "capture_capped": None}])
def test_sweep2_capture_skip_receipts_every_judge_with_the_finalize_receipt(_isolated, monkeypatch, band_fields):
    monkeypatch.setenv("GRADING_MODE", "capture")
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch, closes_left=1)
    row = _row(**band_fields)
    _write(_isolated, row)

    receipted = resolver._run_keyed_effect_once(
        KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
    )

    assert receipted is True
    assert nudged == []
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    for name in NAMES:
        assert expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")


def _signal_row():
    return _row(
        horizon_type="hour",
        signal_contributions={"rsi": {"score": 0.9}, "volume": {"score": 0.1}},
        active_signals=["rsi", "volume"],
    )


def _timeout_on(monkeypatch, prefix, *, check=False, write=False):
    hits = []

    def has(key, effect):
        if check and effect.startswith(prefix):
            hits.append(effect)
            raise expired_recovery.LearningEffectReceiptsLockTimeout("busy")
        return False

    real_write = expired_recovery.write_effect_receipt

    def put(key, effect):
        if write and effect.startswith(prefix):
            hits.append(effect)
            raise expired_recovery.LearningEffectReceiptsLockTimeout("busy")
        return real_write(key, effect)

    monkeypatch.setattr(expired_recovery, "has_effect_receipt", has)
    monkeypatch.setattr(expired_recovery, "write_effect_receipt", put)
    return hits


@pytest.mark.parametrize("phase", ["check", "write"])
def test_sweep3_judge_receipt_lock_timeout_stops_the_flush_on_the_first_hit(_isolated, monkeypatch, phase):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch, closes_left=1)
    hits = _timeout_on(monkeypatch, "judge_nudge:", check=phase == "check", write=phase == "write")
    row = _row()
    _write(_isolated, row)

    with pytest.raises(resolver._FlushStopped):
        resolver._run_keyed_effect_once(
            KEY, "finalize", lambda: resolver._finalize_effects_deferred(row, apply_judge_nudge=True), row
        )

    assert len(hits) == 1
    assert nudged == (["oracle"] if phase == "write" else [])


@pytest.mark.parametrize("phase", ["check", "write"])
def test_sweep3_signal_receipt_lock_timeout_stops_the_flush_on_the_first_hit(_isolated, monkeypatch, phase):
    nudged = []
    monkeypatch.setattr(resolver, "nudge_signal_weight", lambda _h, name, *_a, **_k: nudged.append(name))
    hits = _timeout_on(monkeypatch, "signal:", check=phase == "check", write=phase == "write")
    row = _signal_row()
    _write(_isolated, row)

    with pytest.raises(resolver._FlushStopped):
        resolver._run_keyed_effect_once(KEY, "signal", lambda: resolver._nudge_signal_weights(row, True), row)

    assert len(hits) == 1
    assert nudged == (["rsi"] if phase == "write" else [])


def test_sweep2_non_terminal_paths_write_no_judge_receipt(monkeypatch):
    from internal.council.weights import SoulMapWriteRefused

    def refuse(name, **_kw):
        raise SoulMapWriteRefused("refused")

    monkeypatch.setattr(judge_weights, "nudge_judge", refuse)
    _wire(monkeypatch, closes_left=1)
    summary = tracker.on_prediction_resolved(_row(), apply_judge_nudge=True)
    assert summary["judge_nudge_failed"] == list(NAMES)
    for name in NAMES:
        assert not expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")

    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)
    book = json.loads(open(portfolios.PORTFOLIOS_PATH).read())
    for name in NAMES:
        book[name]["open_positions"] = [{"id": "r1", "netuid": 7}]
        book[name]["closed_positions"] = []
    open(portfolios.PORTFOLIOS_PATH, "w").write(json.dumps(book))
    tracker.on_prediction_resolved(_row(), apply_judge_nudge=True, retry_nudge=NAMES)
    assert nudged == []
    for name in NAMES:
        assert not expired_recovery.has_effect_receipt(KEY, f"judge_nudge:{name}")


def test_sweep4_pre_receipt_closed_row_is_not_renudged_by_a_live_finalize(monkeypatch):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)
    row = _row(learning_effects={"pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": True})

    resolver.atomic_finalize_resolution(
        row, actual_pct=5.0, outcome="hit", correct=True,
        resolved_price=105.0, resolved_at="2026-12-01T01:00:00Z", apply_judge_nudge=True,
    )

    assert nudged == []


def test_sweep4_expired_recovery_replay_of_a_live_row_still_nudges_a_lost_stamp(_isolated, monkeypatch):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)
    row = _row()
    _write(_isolated, row)

    result = expired_recovery.recover_expired_predictions()

    assert result["ok"] is True
    assert sorted(nudged) == sorted(NAMES)


def test_sweep4_reconcile_leaves_a_finalize_pending_row_to_its_finalize(tmp_path, monkeypatch):
    from internal.learning import prediction_loop

    book = json.loads(open(portfolios.PORTFOLIOS_PATH).read())
    for name in NAMES:
        book[name] = {"open_positions": [{"id": "r1", "netuid": 7}], "closed_positions": []}
    open(portfolios.PORTFOLIOS_PATH, "w").write(json.dumps(book))
    closed_rows = []
    monkeypatch.setattr(tracker, "on_prediction_resolved", lambda row, **kw: closed_rows.append((row["id"], kw)))
    monkeypatch.setattr(prediction_loop, "retry_pending_postmortems", lambda *_a, **_k: 0)

    def run(effects):
        ledger = tmp_path / "reconcile.json"
        ledger.write_text(json.dumps({"predictions": [], "resolved": [_row(learning_effects=effects)], "stats": {}}))
        return prediction_loop.reconcile_judge_positions(predictions_path=str(ledger))

    run({"pending": ["finalize"], "done": []})
    assert closed_rows == []
    run({"pending": [], "done": ["finalize"]})
    assert closed_rows == [("r1", {"apply_judge_nudge": False})]


@pytest.mark.parametrize("marker", ["receipted", "indeterminate"])
def test_sweep6_settling_finalize_without_a_replay_clears_the_stale_nudge_warning(_isolated, monkeypatch, marker):
    nudged = _record_nudges(monkeypatch)
    _wire(monkeypatch)
    effects = {"pending": ["finalize"], "done": [], "indeterminate": [], "live": True, "judge_nudge": True}
    if marker == "indeterminate":
        effects["indeterminate"] = ["finalize"]
    else:
        expired_recovery.write_effect_receipt(KEY, "finalize")
    row = _row(learning_effects=effects, side_effect_warnings=["judge_nudge_failed:oracle", "record_prediction_resolved"])
    _write(_isolated, row)

    result = expired_recovery.recover_expired_predictions()

    saved = json.loads(_isolated.read_text())["resolved"][0]
    assert result["ok"] is True
    assert nudged == []
    assert saved["learning_effects"]["pending"] == []
    assert saved["side_effect_warnings"] == ["record_prediction_resolved"]


def test_sweep7_replay_stamps_failed_nudge_warnings_as_expired_recovery(_isolated, monkeypatch):
    def refuse(name, **_kw):
        raise RuntimeError("refused")

    monkeypatch.setattr(judge_weights, "nudge_judge", refuse)
    _wire(monkeypatch)
    callers = []
    real = predictions_store.merge_ledger_changes

    def spy(before, after, **kw):
        callers.append((kw.get("trigger"), kw.get("caller")))
        return real(before, after, **kw)

    monkeypatch.setattr(predictions_store, "merge_ledger_changes", spy)
    _write(_isolated, _row())

    expired_recovery.recover_expired_predictions()

    stamped = [c for t, c in callers if t == "learning_effect_receipt"]
    assert stamped == ["expired_recovery"]
    saved = json.loads(_isolated.read_text())["resolved"][0]
    assert saved["side_effect_warnings"] == [f"judge_nudge_failed:{n}" for n in NAMES]
