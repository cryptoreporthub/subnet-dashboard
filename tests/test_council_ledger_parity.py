"""PR-B parity tests (issue #1743 comment 7821248753 tests 16-20f)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURE_ROOT = Path("tests/fixtures/council_ledger")


def _fixture_dirs():
    if not FIXTURE_ROOT.is_dir():
        return []
    return sorted(p for p in FIXTURE_ROOT.iterdir() if p.is_dir())


@pytest.mark.parametrize("fixture_dir", _fixture_dirs(), ids=lambda p: p.name)
def test_parity_recorded_days(fixture_dir: Path):
    from internal.council_ledger.snapshot import resolve_scoring_snapshot
    from internal.council_ledger.scorer import select_daily_decision_pure, score_universe_pure
    from internal.council.daily_pick import select_daily_pick

    meta = json.loads((fixture_dir / "meta.json").read_text(encoding="utf-8"))
    subnets = json.loads((fixture_dir / "subnets.json").read_text(encoding="utf-8"))
    feed_meta = meta.get("feed_meta") or {}
    as_of = meta["as_of"]
    publish_gate = float(meta.get("publish_gate", 0.5))
    feed_source = meta.get("feed_source_raw") or "taomarketcap"

    snapshot = resolve_scoring_snapshot(subnets, feed_meta, as_of=as_of)
    pure_rows = score_universe_pure(snapshot)
    pure_decision = select_daily_decision_pure(snapshot, publish_gate=publish_gate)

    legacy = select_daily_pick(
        subnets,
        market_context=meta.get("market_context"),
        feed_source=feed_source,
    )
    assert pure_decision["action"] == legacy["action"]
    assert pure_decision["subnet"]["netuid"] == legacy["subnet"]["netuid"]
    assert pure_decision["score"] == legacy["score"]


def test_pure_decision_runtime_no_io(monkeypatch):
    import internal.council_ledger.scorer as scorer

    def _boom(*_a, **_k):
        raise AssertionError("I/O during pure decision")

    monkeypatch.setattr("builtins.open", _boom)
    monkeypatch.setattr(scorer, "score_universe_pure", lambda _snap: [])
    out = scorer.select_daily_decision_pure({})
    assert out["action"] == "HOLD"


def test_prewarm_not_called_inside_selection(monkeypatch):
    from internal.council import daily_pick

    calls = []

    def _prewarm():
        calls.append(True)
        return True

    monkeypatch.setattr(
        "internal.indicators.tmc_singleflight.prewarm",
        _prewarm,
        raising=False,
    )
    daily_pick.select_daily_pick([], feed_source="taomarketcap")
    assert calls == []


def test_blockers_pure_gate_argument():
    from internal.council_ledger.scorer import evaluate_publish_blockers_pure

    candidate = {
        "netuid": 1,
        "tradable": True,
        "confidence": 0.55,
        "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 1.0},
    }
    audit = {"approved": True}
    blocked_hi_gate = evaluate_publish_blockers_pure(
        candidate, audit, feed_source_raw="live", price=1.0, publish_gate=0.60
    )
    clear_lo_gate = evaluate_publish_blockers_pure(
        candidate, audit, feed_source_raw="live", price=1.0, publish_gate=0.50
    )
    assert "confidence_below_gate" in blocked_hi_gate
    assert "confidence_below_gate" not in clear_lo_gate