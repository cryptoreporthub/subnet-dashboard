"""LEDGER-0 tick hygiene: heal sees today's day row, not an older one; trail/soul-map writes never delay the tick.

Pin: bcea3084 (#1731). Failing-first where marked.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from internal.learning.ledger_heal import heal_daily_pick_ledger


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _sample_daily(netuid: int = 15, price: float = 1.23, date: str | None = None) -> dict:
    return {
        "date": date or _today(),
        "status": "ok",
        "action": "long",
        "has_pick": True,
        "pick_netuid": netuid,
        "pick": {
            "action": "long",
            "final_confidence": 0.485,
            "subnet": {"netuid": netuid, "name": f"SN{netuid}", "price": price},
            "prediction": {"predicted_pct": 2.5, "horizon_hours": 4, "reference_price": price},
        },
    }


def _seed_with_older_day_row(preds: Path, netuid: int, older_date: str) -> None:
    _write_json(preds, {
        "predictions": [
            {
                "id": f"old-day-{netuid}",
                "netuid": netuid,
                "horizon_type": "day",
                "status": "pending",
                "shadow": False,
                "pick_date": older_date,
                "created_at": f"{older_date}T07:00:00Z",
                "predicted_pct": 2.5,
            }
        ],
        "resolved": [],
        "stats": {},
    })


def test_0g_heal_detects_missing_row_despite_older_row(tmp_path, monkeypatch):
    """With only an OLDER day row for the netuid, heal reports the row missing and writes it."""
    from internal.learning import ledger_heal

    fixed = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(ledger_heal, "_utcnow", lambda: fixed)
    today = fixed.strftime("%Y-%m-%d")

    preds = tmp_path / "predictions.json"
    daily_path = tmp_path / "daily_picks.json"
    older = (fixed - __import__("datetime").timedelta(days=3)).strftime("%Y-%m-%d")
    _seed_with_older_day_row(preds, 15, older)
    _write_json(daily_path, [_sample_daily(15, 1.23, today)])

    # _daily_pick_today lives in loop_health and reads its OWN _utcnow.
    from internal.learning import loop_health
    monkeypatch.setattr(loop_health, "_utcnow", lambda: fixed)

    result = heal_daily_pick_ledger(
        daily_picks_path=str(daily_path), predictions_path=str(preds), dry_run=True,
    )
    # Dry-run must say it WOULD heal (the older row must not look like enough).
    assert result.get("dry_run") is True
    assert result.get("reason") == "no_reference_price" or result.get("would_record") == 15


def test_0a_held_soul_map_lock_does_not_delay_mirror(tmp_path, monkeypatch):
    """A held soul-map writer lock returns the mirror promptly (0a), never waits
    out the 5s deadline, and never raises."""
    import time

    from internal.learning import prediction_loop
    from internal.store.soul_map_io import _lock_for

    sm_path = str(tmp_path / "soul_map.json")
    writer = _lock_for(sm_path + ".writers")
    assert writer.acquire(blocking=False)

    pick = {"action": "long", "scenario_tags": {}}
    prediction = {"id": "p-0a", "name": "SN1", "netuid": 1, "created_at": "2026-12-16T00:00:00Z"}

    start = time.monotonic()
    try:
        prediction_loop._mirror_pick_to_soul_map(
            pick, prediction, "day", soul_map_path=sm_path
        )
    finally:
        writer.release()
    elapsed = time.monotonic() - start
    assert elapsed < 2.0, f"mirror blocked {elapsed:.2f}s under held lock"


def test_0b_published_pick_skip_is_logged(tmp_path, monkeypatch, caplog):
    """A published LONG whose ledger write is skipped logs
    `daily_pick.prediction_missing` with the reason (0b, F5)."""
    import logging

    from internal.council import daily_pick_engine
    from internal.learning import prediction_loop as pl

    monkeypatch.setattr(daily_pick_engine, "DAILY_PICKS_PATH", str(tmp_path / "daily_picks.json"))
    # Mirror test_daily_pick_and_hour._stub_recorders for the companion recorder.
    monkeypatch.setattr("internal.learning.prediction_loop.record_hold_decision", lambda *a, **k: None)

    def _scored_pick(_subnets, _ctx, **_kw):
        return {
            "subnet": {"netuid": 1, "name": "Apex", "symbol": "APEX"},
            "score": 70.0,
            "confidence": 0.80,
            "final_confidence": 0.80,
            "action": "long",
            "expert_contributions": {},
            "scenario_tags": {},
            "audit": {"approved": True, "concerns": []},
            "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 1.0},
            "prediction": {
                "statement": "predicted to move +1.0% within 24 hours",
                "horizon_hours": 24,
                "reference_price": 0.05,
            },
        }
    monkeypatch.setattr(daily_pick_engine, "select_daily_pick", _scored_pick)
    # Simulate an uncommitted write: record_pick returns SKIPPED duplicate.
    def _skipped(*_a, **_k):
        return pl.PickRecord(pl.PickRecordKind.SKIPPED, None, reason="duplicate")
    monkeypatch.setattr("internal.learning.prediction_loop.record_pick", _skipped)

    subnets = [{"netuid": 1, "name": "Apex", "symbol": "APEX", "price": 0.05, "volume": 500_000}]
    with caplog.at_level(logging.WARNING, logger="internal.council.daily_pick_engine"):
        daily_pick_engine.get_or_create_today_pick(subnets, {}, force=True, feed_source="taomarketcap")

    match = [m for m in caplog.messages if "daily_pick.prediction_missing" in m]
    assert match, "expected daily_pick.prediction_missing log"
    assert any("reason=duplicate" in m for m in match), f"missing reason in {match}"


def _sm_path_fixture(tmp_path, monkeypatch):
    """Point resolver predictions to a temp file, clear the hit-rate cache."""
    pred_path = str(tmp_path / "predictions.json")
    monkeypatch.setattr("internal.council.resolver.PREDICTIONS_PATH", pred_path)
    from internal.council import state_vector as sv

    sv.clear_resolver_hit_rate_cache()
    return pred_path, sv


def test_0c_hit_rate_uses_grade_eligible_predicate(tmp_path, monkeypatch):
    """0c: shadow, pump-desk, expired, duplicate, excluded, and missing-correct
    rows are NOT counted in the resolver hit rate; grade-eligible rows are."""
    import json

    monkeypatch.setenv("LEARNING_FREEZE", "off")
    pred_path, sv = _sm_path_fixture(tmp_path, monkeypatch)

    def row(outcome="resolved", correct=True, **kw):
        base = {
            "outcome": outcome, "correct": correct, "name": "SN", "netuid": 1,
            "scoring_purpose": "self",
        }
        base.update(kw)
        return base

    resolved = [
        # --- grade-eligible: 3 hits, 1 miss ---
        row(outcome="resolved", correct=True),                   # hit
        row(outcome="resolved", correct=True),                   # hit
        row(outcome="resolved", correct=True),                   # hit
        row(outcome="resolved", correct=False),                  # miss
        # --- excluded kinds, must not count ---
        row(correct=True, shadow=True),                          # shadow
        row(correct=True, counterfactual=True),                  # counterfactual
        row(correct=True, pick_source="pump_lead"),              # pump-desk claim
        row(outcome="expired", correct=True),                    # expired
        row(outcome="duplicate", correct=True),                  # duplicate
        row(outcome="ungradeable", correct=True),                # ungradeable
        row(correct=True, reference_price=0.05, resolved_price=50),  # price-unit mismatch
        row(correct=None),                                       # not graded
    ]
    with open(pred_path, "w") as f:
        json.dump({"predictions": [], "resolved": resolved}, f)

    rate = sv._resolver_hit_rate(min_n=1)
    # Only the 4 grade-eligible count → 3/4 = 0.75
    assert rate == pytest.approx(0.75), f"got {rate}"


def test_0d_hit_rate_frozen_returns_none(tmp_path, monkeypatch):
    """0d: while learning is frozen, the resolver hit rate is None (no-history
    path), even with enough grade-eligible outcomes."""
    import json

    # Frozen: unset env (fail-closed) → learning_frozen() True.
    monkeypatch.delenv("LEARNING_FREEZE", raising=False)
    pred_path, sv = _sm_path_fixture(tmp_path, monkeypatch)

    resolved = [
        {"outcome": "resolved", "correct": True, "name": "SN", "netuid": 1,
         "scoring_purpose": "self", "pump_desk": False}
        for _ in range(40)
    ]
    with open(pred_path, "w") as f:
        json.dump({"predictions": [], "resolved": resolved}, f)

    assert sv._resolver_hit_rate(min_n=30) is None, "frozen hit rate must be None"


def test_0h2_try_write_never_steals_a_held_reader_lock(tmp_path):
    """Regression for the lock-steal P0: when the reader lock is already held,
    try_write_soul_map returns DECLINED (reader_busy) and must NOT release the
    other thread's lock (which raised RuntimeError / corrupted concurrency)."""
    import threading

    from internal.store.soul_map_io import _lock_for, try_write_soul_map
    from internal.store.soul_map_io import WriteOutcome

    sm_path = str(tmp_path / "soul_map.json")
    reader = _lock_for(sm_path)

    # Thread A holds the reader lock (as a concurrent read_soul_map would).
    got = []
    holder_ready = threading.Event()

    def hold_reader():
        assert reader.acquire(blocking=False)
        got.append("reader_held")
        # Let the main thread try the write, then release cleanly.
        holder_ready.set()
        threading.Event().wait(0.3)
        reader.release()
        got.append("reader_left_without_error")

    t = threading.Thread(target=hold_reader)
    t.start()
    # Give A time to hold the reader lock (block on the event, not a spin).
    assert holder_ready.wait(timeout=5), "reader thread never acquired the lock"
    assert "reader_held" in got

    def _apply(_data):
        raise AssertionError("must not persist when reader is busy")

    result = try_write_soul_map(_apply, sm_path)
    t.join()

    assert result.outcome is WriteOutcome.DECLINED, f"expected DECLINED, got {result.outcome}"
    assert result.detail == "reader_busy", f"detail={result.detail}"
    # The reader thread must have released its own lock cleanly (no RuntimeError
    # from the write stealing it), and the mirror must not have applied.
    assert "reader_left_without_error" in got, f"lock was stolen: {got}"


def test_0g2_heal_live_writes_pick_date_for_today(tmp_path, monkeypatch):
    """P1: heal is wall-today keyed; a live heal of today's daily record must write
    a day row with pick_date == today's date (not the older pending row's date),
    and a second live heal is idempotent."""
    from internal.learning import ledger_heal, loop_health

    # Wall clock fixed at 2026-12-18, so the heal target is today's record.
    fixed = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    daily_date = fixed.strftime("%Y-%m-%d")
    monkeypatch.setattr(ledger_heal, "_utcnow", lambda: fixed)
    monkeypatch.setattr(loop_health, "_utcnow", lambda: fixed)

    preds = tmp_path / "predictions.json"
    daily_path = tmp_path / "daily_picks.json"
    older = (fixed - __import__("datetime").timedelta(days=3)).strftime("%Y-%m-%d")
    _seed_with_older_day_row(preds, 15, older)
    _write_json(daily_path, [_sample_daily(15, 1.23, daily_date)])

    result = heal_daily_pick_ledger(
        daily_picks_path=str(daily_path), predictions_path=str(preds), dry_run=False,
    )
    assert result.get("healed") is True, f"expected a heal write, got {result}"
    from internal.learning.predictions_store import load_predictions
    stored = load_predictions(path=str(preds)).get("predictions") or []
    day_rows = [r for r in stored if r.get("netuid") == 15 and r.get("horizon_type") == "day"]
    assert any(r.get("pick_date") == daily_date for r in day_rows), (
        f"expected a heal row keyed to {daily_date}, got pick_dates="
        f"{[r.get('pick_date') for r in day_rows]}"
    )
    # A second live heal on the same record must be idempotent (ledger present,
    # same rows — not a doubled ledger).
    first_count = len(day_rows)
    retry = heal_daily_pick_ledger(
        daily_picks_path=str(daily_path), predictions_path=str(preds), dry_run=False,
    )
    assert retry.get("reason") == "ledger_present", retry
    day_rows_after = [r for r in load_predictions(path=str(preds)).get("predictions") or []
                      if r.get("netuid") == 15 and r.get("horizon_type") == "day"]
    assert len(day_rows_after) == first_count, (
        f"heal must be idempotent: rows went {first_count} -> {len(day_rows_after)}"
    )
