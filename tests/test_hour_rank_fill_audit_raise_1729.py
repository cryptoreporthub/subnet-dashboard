"""#1729: one hour rank whose audit raises is dropped; audited ranks are still served."""

from __future__ import annotations

import server as srv
from tests.fail_closed_testutil import live_feed_kwargs, stub_hourly_scoring


def test_rank_fill_survives_audit_raising_for_one_rank(monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    subnets = [
        {"netuid": n, "name": f"S{n}", "symbol": f"S{n}", "price": 1.0 + n, "volume": 9000, "emission": float(n)}
        for n in (1, 2, 3, 4)
    ]

    def fake_score_universe(rows, ctx, *, score_hour, score_day):
        hour = [
            {
                "subnet": sn,
                "score": {
                    "total_score": 70.0 - sn["netuid"],
                    "confidence": 0.9,
                    "expert_contributions": {},
                    "scenario_tags": {},
                },
            }
            for sn in rows
        ]
        return hour, []

    monkeypatch.setattr("internal.council.score_cache.score_universe", fake_score_universe)
    monkeypatch.setattr(srv, "_record_pick_in_learning_loop", lambda *a, **k: None)
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction", lambda *a, **k: None
    )

    def audit(candidate, _subnets):
        if candidate["netuid"] == 2:
            raise RuntimeError("audit backend down")
        return {"approved": True, "concerns": [], "adjusted_confidence": 0.9}

    monkeypatch.setattr("internal.council.hourly_pick.audit_daily_pick", audit)

    picks = srv._ordered_hour_picks(
        subnets, {}, limit=3, **live_feed_kwargs(srv._ordered_hour_picks)
    )

    netuids = [p["netuid"] for p in picks]
    assert netuids[0] == 1
    assert 2 not in netuids
    assert netuids == [1, 3, 4]
    assert all((p.get("audit") or {}).get("approved") is True for p in picks)


def test_rank_one_is_recorded_when_fill_scoring_raises(monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    subnets = [
        {"netuid": n, "name": f"S{n}", "symbol": f"S{n}", "price": 1.0 + n, "volume": 9000, "emission": float(n)}
        for n in (1, 2, 3)
    ]
    recorded = []
    monkeypatch.setattr(srv, "_record_pick_in_learning_loop", lambda pick, *a, **k: recorded.append(pick))
    monkeypatch.setattr(
        "internal.council.score_cache.score_universe",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("fill boom")),
    )

    picks = srv._ordered_hour_picks(
        subnets, {}, limit=3, **live_feed_kwargs(srv._ordered_hour_picks)
    )

    assert recorded
    assert recorded[0]["subnet"]["netuid"] == 1
    assert picks[0]["netuid"] == 1
