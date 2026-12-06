"""A learning effect is receipted only when it applied.

A revoked cycle, a failed judge nudge and a failed pump calibration all used to return
normally, so the flush and the recovery sweep wrote a durable "done" receipt for work
that never ran. These tests observe the receipts journal and the ledger marker.
"""

from __future__ import annotations

import json

import pytest

from internal.council import pick_history, prediction_trace, resolver
from internal.judges import portfolios, tracker, weights as judge_weights
from internal.learning import expired_recovery, predictions_store, trail_events

KEY = ("id", "r1")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    receipts = tmp_path / "learning_effect_receipts.json"
    monkeypatch.setattr(expired_recovery, "LEARNING_EFFECT_RECEIPTS_PATH", str(receipts), raising=False)
    monkeypatch.setenv("LEARNING_EFFECT_RECEIPTS_PATH", str(receipts))
    book = tmp_path / "judge_portfolios.json"
    book.write_text("{}")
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
        "id": "r1",
        "netuid": 7,
        "status": "resolved",
        "outcome": "hit",
        "correct": True,
        "actual_pct": 3.0,
        "resolved_price": 103.0,
        "resolved_at": "2026-07-01T12:00:00Z",
        "reference_price": 100.0,
        "predicted_pct": 5.0,
        "direction": "up",
        "expert": "quant",
        "learning_effects": {
            "pending": ["finalize"],
            "done": [],
            "indeterminate": [],
            "live": True,
            "judge_nudge": True,
        },
    }
    row.update(extra)
    return row


def _write(ledger, row):
    ledger.write_text(json.dumps({"predictions": [], "resolved": [row], "stats": {}}))


def _effects_on_disk(ledger):
    return json.loads(ledger.read_text())["resolved"][0]["learning_effects"]


class _Judge:
    def __init__(self, name, closes):
        self.name = name
        self._closes = closes

    def close_position(self, _prediction, actual_pct, outcome):
        return {"pnl_pct": 1.0} if self._closes else None

    def record_postmortem(self, *_a, **_k):
        return None


def _wire_judges(monkeypatch, names=("oracle", "echo", "pulse"), closes=True):
    monkeypatch.setattr(tracker, "all_judges", lambda: [_Judge(n, closes) for n in names])
    if not closes:
        # Already closed: the book holds the closed position. A stamped retry nudges only a judge
        # that holds the row closed, so it must be in the book, not just stubbed as a None close.
        book = {n: {"open_positions": [], "closed_positions": [{"id": "r1", "netuid": 7}]} for n in names}
        with open(portfolios.PORTFOLIOS_PATH, "w", encoding="utf-8") as handle:
            json.dump(book, handle)


def test_revoked_replay_leaves_no_receipt_and_the_effect_pending(_isolated, monkeypatch):
    _write(_isolated, _row())
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: True)

    result = expired_recovery.recover_expired_predictions()

    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    assert _effects_on_disk(_isolated)["pending"] == ["finalize"]
    assert result["ok"] is False


def test_revoked_impact_effect_is_not_receipted(_isolated, monkeypatch):
    calls = []
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: True)
    monkeypatch.setattr(resolver, "_nudge_impact_strength", lambda *_a: calls.append("impact"))
    pred = _row()

    receipted = resolver._run_keyed_effect_once(
        KEY, "impact", lambda: resolver._apply_impact_guarded(pred, True), pred
    )

    assert receipted is False
    assert calls == []
    assert not expired_recovery.has_effect_receipt(KEY, "impact")


def test_swallowed_judge_nudge_is_not_receipted(_isolated, monkeypatch):
    attempts = []

    def boom(name, **_kw):
        attempts.append(name)
        raise OSError("disk full")

    _wire_judges(monkeypatch)
    monkeypatch.setattr(judge_weights, "nudge_judge", boom)
    pred = _row()

    receipted = resolver._run_keyed_effect_once(
        KEY,
        "finalize",
        lambda: resolver._finalize_effects_deferred(pred, apply_judge_nudge=True),
        pred,
    )

    assert attempts == ["oracle", "echo", "pulse"]
    assert receipted is False
    assert not expired_recovery.has_effect_receipt(KEY, "finalize")
    assert pred["side_effect_warnings"] == [
        "judge_nudge_failed:oracle",
        "judge_nudge_failed:echo",
        "judge_nudge_failed:pulse",
    ]


def test_retry_renudges_a_closed_position_and_only_then_receipts(_isolated, monkeypatch):
    nudged = []
    state = {"fail": True}

    def nudge(name, **_kw):
        nudged.append(name)
        if state["fail"]:
            raise OSError("disk full")
        return 1.0

    monkeypatch.setattr(judge_weights, "nudge_judge", nudge)
    pred = _row()
    _write(_isolated, pred)

    _wire_judges(monkeypatch, closes=True)
    first = resolver._run_keyed_effect_once(
        KEY,
        "finalize",
        lambda: resolver._finalize_effects_deferred(pred, apply_judge_nudge=True),
        pred,
    )
    assert first is False and nudged == ["oracle", "echo", "pulse"]
    # The flush stamps the warnings on the saved row in its final ledger write.
    saved = _row(side_effect_warnings=list(pred["side_effect_warnings"]))
    _write(_isolated, saved)

    nudged.clear()
    state["fail"] = False
    _wire_judges(monkeypatch, closes=False)  # positions are closed now: close_position -> None
    result = expired_recovery.recover_expired_predictions()

    assert nudged == ["oracle", "echo", "pulse"]
    assert result["ok"] is True
    assert expired_recovery.has_effect_receipt(KEY, "finalize")
    assert _effects_on_disk(_isolated)["pending"] == []


def test_retry_nudges_only_the_judges_whose_nudge_failed(_isolated, monkeypatch):
    nudged = []
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda name, **_kw: nudged.append(name) or 1.0)
    _wire_judges(monkeypatch, closes=False)
    _write(_isolated, _row(side_effect_warnings=["judge_nudge_failed:echo"]))

    expired_recovery.recover_expired_predictions()

    assert nudged == ["echo"]


def test_failed_pump_calibration_is_not_receipted(_isolated, monkeypatch):
    from internal.learning import pump_calibration

    def boom(**_kw):
        raise OSError("disk full")

    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(pump_calibration, "maybe_adapt_after_resolve", boom)
    pred = _row()

    receipted = resolver._run_keyed_effect_once(
        KEY, "pump", lambda: resolver._adapt_pump_calibration(pred), pred
    )

    assert receipted is False
    assert not expired_recovery.has_effect_receipt(KEY, "pump")


def test_applied_effects_are_still_receipted(_isolated, monkeypatch):
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(judge_weights, "nudge_judge", lambda *_a, **_k: 1.0)
    _wire_judges(monkeypatch)
    pred = _row()

    receipted = resolver._run_keyed_effect_once(
        KEY,
        "finalize",
        lambda: resolver._finalize_effects_deferred(pred, apply_judge_nudge=True),
        pred,
    )

    assert receipted is True
    assert expired_recovery.has_effect_receipt(KEY, "finalize")


def test_failed_scenario_record_is_failed_not_applied(monkeypatch):
    """A scenario write that raises must report FAILED, so the effect stays pending."""
    from internal.council import scenario_memory

    def _broken(**_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(scenario_memory, "record_outcome", _broken)
    pred = {"id": "r-scn", "netuid": 7, "direction": "up", "predicted_pct": 1.0, "name": "s"}

    result = resolver._record_scenario_outcome(pred, -5.0, "miss", False, "oracle")

    assert result is resolver.EffectResult.FAILED


def test_failed_signal_nudge_is_failed_not_applied(monkeypatch):
    """A per-signal nudge that raises must report FAILED, not APPLIED."""

    def _broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(resolver, "nudge_signal_weight", _broken)
    pred = {
        "id": "r-sig",
        "netuid": 7,
        "horizon_type": "hour",
        "signal_contributions": {"rsi": {"score": 0.9}},
        "active_signals": ["rsi"],
    }

    result = resolver._nudge_signal_weights(pred, False)

    assert result is resolver.EffectResult.FAILED


def test_move_effects_raises_when_a_found_row_cannot_hold_the_stamp(_isolated):
    """A row that matches the key but has no learning_effects dict is not stamped, so it must raise."""
    ledger = _isolated
    ledger.write_text(json.dumps({"predictions": [{"id": "r9", "netuid": 7, "status": "resolved"}], "resolved": []}))

    with pytest.raises(RuntimeError):
        expired_recovery.move_effects_on_ledger([(("id", "r9"), "expert")])


def _refuse_soul_map_writes(monkeypatch):
    from internal.council import weights

    monkeypatch.setattr(weights, "_mutate_raw", lambda *_a, **_k: False)
    monkeypatch.setattr(weights, "_write_mutate", lambda *_a, **_k: (False, False))


_NUDGE_ROW = {
    "id": "r-nudge",
    "netuid": 7,
    "direction": "up",
    "horizon_type": "hour",
    "expert": "quant",
    "pick_source": "council",
    "signal_source": "quant",
    "signal_contributions": {"rsi": {"score": 0.9}},
    "active_signals": ["rsi"],
}


def test_refused_soul_map_write_fails_the_expert_nudge(monkeypatch):
    """A refused soul_map write must not be receipted as applied."""
    _refuse_soul_map_writes(monkeypatch)

    result = resolver._nudge_attributed_expert(dict(_NUDGE_ROW), correct=True, stamped_expert="quant")

    assert result is resolver.EffectResult.FAILED


def test_refused_soul_map_write_fails_the_signal_nudge(monkeypatch):
    _refuse_soul_map_writes(monkeypatch)

    result = resolver._nudge_signal_weights(dict(_NUDGE_ROW), True)

    assert result is resolver.EffectResult.FAILED


def test_expert_missing_from_the_weights_is_still_applied(tmp_path, monkeypatch):
    """No such expert in the soul map is a no-op, not a failed write."""
    from internal.council import weights

    soul = tmp_path / "soul_map.json"
    soul.write_text(json.dumps({"adversarial_state": {"council_weights": {"oracle": 1.0}}}))
    monkeypatch.setattr(weights, "SOUL_MAP_PATH", str(soul))
    monkeypatch.setattr(weights, "repair_stale_contrarian_weights", lambda *_a, **_k: None)

    result = resolver._nudge_attributed_expert(dict(_NUDGE_ROW), correct=True, stamped_expert="quant")

    assert result is resolver.EffectResult.APPLIED


def test_replay_mode_nudges_are_still_applied(monkeypatch):
    monkeypatch.setattr(resolver, "_in_replay_mode", lambda: True)
    _refuse_soul_map_writes(monkeypatch)

    assert resolver._nudge_attributed_expert(dict(_NUDGE_ROW), correct=True, stamped_expert="quant") is resolver.EffectResult.APPLIED
    assert resolver._nudge_signal_weights(dict(_NUDGE_ROW), True) is resolver.EffectResult.APPLIED


@pytest.mark.parametrize("staged", [1.0, None])
def test_raising_impact_nudge_is_failed(monkeypatch, staged):
    def _broken(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(resolver, "nudge_impact_strength", _broken)
    pred = {"id": "r-imp", "netuid": 7}

    result = resolver._apply_impact_guarded(pred, True, staged=staged)

    assert result is resolver.EffectResult.FAILED
    assert pred.get("impact_strength_after") is None


@pytest.mark.parametrize("staged", [1.5, None])
def test_refused_soul_map_write_fails_the_impact_nudge(monkeypatch, staged):
    _refuse_soul_map_writes(monkeypatch)
    monkeypatch.delenv("IMPACT_STRENGTH", raising=False)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    pred = {"id": "r-imp", "netuid": 7, "impact_tier": "small"}

    result = resolver._apply_impact_guarded(pred, True, staged=staged)

    assert result is resolver.EffectResult.FAILED


@pytest.mark.parametrize("staged", [1.5, None])
def test_impact_strength_env_override_is_still_applied(monkeypatch, staged):
    _refuse_soul_map_writes(monkeypatch)
    monkeypatch.setenv("IMPACT_STRENGTH", "1.5")
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    pred = {"id": "r-imp", "netuid": 7, "impact_tier": "small"}

    result = resolver._apply_impact_guarded(pred, True, staged=staged)

    assert result is resolver.EffectResult.APPLIED


def test_refused_impact_write_in_recovery_is_not_receipted(_isolated, monkeypatch):
    monkeypatch.delenv("IMPACT_STRENGTH", raising=False)
    _refuse_soul_map_writes(monkeypatch)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    row = _row()
    row["learning_effects"]["pending"] = ["impact"]
    row["impact_tier"] = "small"
    _write(_isolated, row)

    result = expired_recovery.recover_expired_predictions()

    assert not expired_recovery.has_effect_receipt(KEY, "impact")
    assert _effects_on_disk(_isolated)["pending"] == ["impact"]
    assert result["ok"] is False


def test_impact_nudge_returns_an_effect_result(monkeypatch):
    """The nudge itself reports FAILED or APPLIED, so no caller reads a None as success."""
    monkeypatch.delenv("IMPACT_STRENGTH", raising=False)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    pred = {"id": "r-imp", "netuid": 7, "impact_tier": "small"}

    monkeypatch.setattr(resolver, "nudge_impact_strength", lambda *_a, **_k: 1.5)
    assert resolver._nudge_impact_strength(dict(pred), True) is resolver.EffectResult.APPLIED

    def _refused(*_a, **_k):
        raise RuntimeError("refused")

    monkeypatch.setattr(resolver, "nudge_impact_strength", _refused)
    assert resolver._nudge_impact_strength(dict(pred), True) is resolver.EffectResult.FAILED


def test_revoked_impact_replay_does_not_nudge_or_receipt(_isolated, monkeypatch):
    """Recovery replays impact through the same revoke guard as the live flush."""
    calls = []
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: True)
    monkeypatch.setattr(resolver, "nudge_impact_strength", lambda *_a, **_k: calls.append("impact") or 1.5)
    row = _row()
    row["learning_effects"]["pending"] = ["impact"]
    row["impact_tier"] = "small"
    _write(_isolated, row)

    result = expired_recovery.recover_expired_predictions()

    assert calls == []
    assert not expired_recovery.has_effect_receipt(KEY, "impact")
    assert _effects_on_disk(_isolated)["pending"] == ["impact"]
    assert result["ok"] is False


def test_impact_trail_failure_does_not_repeat_a_persisted_nudge(_isolated, monkeypatch):
    """The weight is saved once nudge_impact_strength returns, so a trail failure must not leave the effect pending."""
    from internal.learning import trail_bus

    calls = []
    monkeypatch.delenv("IMPACT_STRENGTH", raising=False)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(resolver, "load_impact_strength", lambda: 1.0, raising=False)
    monkeypatch.setattr("internal.council.weights.load_impact_strength", lambda: 1.0)
    monkeypatch.setattr(resolver, "nudge_impact_strength", lambda *_a, **_k: calls.append("nudge") or 1.5)

    def _trail_down(**_kw):
        raise RuntimeError("trail down")

    monkeypatch.setattr(trail_bus, "emit_impact_strength_change", _trail_down)
    row = _row()
    row["learning_effects"]["pending"] = ["impact"]
    row["impact_tier"] = "small"
    _write(_isolated, row)

    expired_recovery.recover_expired_predictions()
    expired_recovery.recover_expired_predictions()

    assert calls == ["nudge"]
    assert expired_recovery.has_effect_receipt(KEY, "impact")
    assert _effects_on_disk(_isolated)["pending"] == []
