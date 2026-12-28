"""Issue #1765 PR 2b: scoring reads cached candles only and ignores charts copied from TAO."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from internal.analytics import root_context
from internal.council import daily_pick, hourly_pick, state_vector as sv
from internal.council.recovery_context import prefer_own_chart
from internal.council_ledger import scorer as ledger_scorer
from internal.council_ledger.snapshot import resolve_scoring_snapshot
from internal.signal_hub import anomaly
from internal.signals import pipeline

MC = {"skip_pump_overlay": True, "resolver_hit_rate": None}


def _row(source="geckoterminal", count=35):
    now = datetime.now(timezone.utc)
    candles = [
        {
            "timestamp": (now - timedelta(hours=count - i)).isoformat(),
            "open": 1.0 + i * 0.02,
            "high": 1.03 + i * 0.02,
            "low": 0.97 + i * 0.02,
            "close": 1.0 + i * 0.02,
            "volume": 100.0 + i,
        }
        for i in range(count)
    ]
    return {"source": source, "unit": "tao", "candles": candles}


def _sn(netuid=7):
    return {
        "netuid": netuid,
        "name": f"S{netuid}",
        "price": 1.7,
        "price_change_24h": 4.5,
        "price_change_7d": 10.0,
        "volume": 50000.0,
        "emission": 0.02,
        "apy": 12.0,
    }


@pytest.fixture
def fetches(monkeypatch):
    calls = []
    monkeypatch.setattr(sv, "_load_price_cache", lambda: {})
    monkeypatch.setattr(sv, "_lazy_fill_price_candles", lambda nid: calls.append(nid) or [])
    return calls


def test_scoring_paths_never_fetch_on_a_cold_cache(fetches):
    sn = _sn()
    sv.score_subnet_for_hour(sn, dict(MC))
    sv.score_subnet_for_day(sn, dict(MC))
    sv.build_subnet_state_vector(7, [sn], registry={})
    sv._compute_technical_score(sn, "hour")
    hourly_pick.pick_reasons(sn, None)
    pipeline.build_signal(sn, dict(MC))
    assert fetches == []


def test_hour_score_uses_the_shared_cache_snapshot(fetches):
    out = sv.score_subnet_for_hour(_sn(), {**MC, "_price_cache_override": {"7": _row()}})
    assert out["expert_contributions"]["signal_contributions"]


@pytest.mark.parametrize(
    "source", ["taomarketcap", "taomarketcap_derived", "blockmachine", "blockmachine_derived"]
)
@pytest.mark.parametrize("score", [sv.score_subnet_for_hour, sv.score_subnet_for_day])
def test_tao_derived_candles_give_no_chart_signals(fetches, score, source):
    derived = score(_sn(), {**MC, "_price_cache_override": {"7": _row(source)}})
    empty = score(_sn(), {**MC, "_price_cache_override": {}})
    assert derived["expert_contributions"]["signal_contributions"] == {}
    assert derived["recovery_context"]["price_structure"]["available"] is False
    assert derived["total_score"] == empty["total_score"]
    assert derived["confidence"] == empty["confidence"]


def test_lazy_filled_derived_row_gives_no_history(monkeypatch):
    row = _row("taomarketcap_derived")
    caches = iter([{}, {"7": row}])
    monkeypatch.setattr(sv, "_load_price_cache", lambda: next(caches))
    monkeypatch.setattr(sv, "_lazy_fill_price_candles", lambda _nid: row["candles"])
    assert sv._get_price_history(7, _sn(), allow_hydration=True)["closes"] == []


def test_tao_volume_spike_is_not_a_subnet_signal():
    def hits(source):
        row = _row(source)
        row["candles"][-1]["volume"] = 10_000.0
        found = anomaly.evaluate_subnet_anomalies(
            _sn(), cache={"7": row}, population_changes=[4.5]
        )
        return {hit["type"] for hit in found}

    assert "volume_spike" in hits("geckoterminal")
    assert hits("taomarketcap_derived") == set()


@pytest.mark.parametrize("source, drawn", [("geckoterminal", True), ("blockmachine_derived", False)])
def test_sparkline_only_draws_the_subnets_own_chart(monkeypatch, source, drawn):
    monkeypatch.setattr(sv, "_load_price_cache", lambda: {"7": _row(source)})
    assert bool(root_context.spark_closes_cached_only(_sn())) is drawn


def test_build_signal_uses_the_shared_cache_snapshot(fetches, monkeypatch):
    seen = []
    real = sv._compute_technical_indicators

    def spy(sn, **kwargs):
        seen.append(len((kwargs.get("price_history") or {}).get("closes") or []))
        return real(sn, **kwargs)

    monkeypatch.setattr(sv, "_compute_technical_indicators", spy)
    monkeypatch.setattr(sv, "score_subnet_for_hour", lambda *_a, **_k: {})
    pipeline.build_signal(_sn(), {**MC, "_price_cache_override": {"7": _row()}})
    assert seen == [35]


def test_prefer_own_chart_needs_thirty_candles_and_falls_back():
    def row(length):
        return {"recovery_context": {"price_structure": {"history_length": length}}}

    full, thin, none = row(30), row(29), {"recovery_context": None}
    nested = {"subnet": {}, "score": full}
    assert prefer_own_chart([none, full, thin]) == [full]
    assert prefer_own_chart([{"subnet": {}, "score": thin}, nested]) == [nested]
    assert prefer_own_chart([none, thin]) == [none, thin]


def _picker_score(sn, *_args, **_kwargs):
    """SN1 scores higher but has no chart of its own; SN2 has one."""
    own_chart = sn["netuid"] == 2
    return {
        "total_score": 70.0 if own_chart else 80.0,
        "confidence": 0.6,
        "expert_contributions": {"quant": 0.6, "hype": 0.6, "dark_horse": 0.6, "technical": 0.5},
        "scenario_tags": {},
        "recovery_context": {"price_structure": {"history_length": 35 if own_chart else 0}},
        "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 2.0},
    }


def test_every_picker_prefers_a_subnet_with_its_own_chart(monkeypatch):
    subnets = [_sn(1), _sn(2)]
    monkeypatch.setattr(daily_pick, "score_subnet_for_day", _picker_score)
    monkeypatch.setattr(hourly_pick, "score_subnet_for_hour", _picker_score)
    monkeypatch.setattr(ledger_scorer, "score_subnet_for_day", _picker_score)
    hourly_pick.clear_hourly_pick_cache()
    snap = resolve_scoring_snapshot(
        subnets,
        {"market_context": {**MC, "_price_cache_override": {}}, "_universe_snapshot_read": True},
        as_of="2026-12-28T00:15:00Z",
    )
    picks = [
        daily_pick.select_daily_pick(subnets, dict(MC)),
        hourly_pick.select_hourly_pick(subnets, dict(MC)),
        ledger_scorer.select_daily_decision_pure(snap),
        ledger_scorer.select_daily_decision_pure(
            snap, scored_universe=ledger_scorer.score_universe_pure(snap)
        ),
    ]
    hourly_pick.clear_hourly_pick_cache()
    assert [pick["subnet"]["netuid"] for pick in picks] == [2, 2, 2, 2]


def test_top_pick_lists_prefer_a_subnet_with_its_own_chart(monkeypatch):
    from types import SimpleNamespace

    from internal.council import score_snapshots
    from internal.learning import dpick_shortlist

    rows = [{**_picker_score({"netuid": n}), "netuid": n} for n in (1, 2)]
    served = SimpleNamespace(label=lambda **_k: {})
    monkeypatch.setattr(
        score_snapshots, "_served_snapshot_tuple", lambda *_a: ({"hour": rows, "day": rows}, 1.0, served)
    )
    top = score_snapshots.build_top_picks_from_snapshot([_sn(1), _sn(2)])
    assert [row["netuid"] for row in top["hour_picks"] + top["day_picks"]] == [2, 2]
    monkeypatch.setattr(
        score_snapshots,
        "day_scored_from_snapshot",
        lambda _s: [{"subnet": _sn(n), "score": _picker_score({"netuid": n})} for n in (1, 2)],
    )
    shortlist = dpick_shortlist.build_deliberation_shortlist([_sn(1), _sn(2)])
    assert shortlist["alternatives"] == []
    assert shortlist["total_considered"] == 2


def test_ordered_hour_picks_rank_fill_prefers_own_chart(monkeypatch):
    """Rank 2/3 fill in server._ordered_hour_picks must not promote a chartless subnet."""
    import server as srv

    from tests.fail_closed_testutil import live_feed_kwargs, stub_hourly_scoring

    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    subnets = [
        {
            "netuid": n,
            "name": f"S{n}",
            "symbol": f"S{n}",
            "price": 12.0,
            "volume": 500_000.0,
            "emission": float(n),
        }
        for n in (1, 2, 3, 4)
    ]

    def fake_score_universe(rows, ctx, *, score_hour, score_day):
        hour = []
        for sn in rows:
            uid = sn["netuid"]
            own_chart = uid in (2, 3)
            hour.append(
                {
                    "subnet": sn,
                    "score": {
                        "total_score": 95.0 if uid == 4 else 40.0 + float(uid),
                        "confidence": 0.9,
                        "expert_contributions": {},
                        "scenario_tags": {},
                        "recovery_context": {
                            "price_structure": {"history_length": 35 if own_chart else 0}
                        },
                        "signal_impact": {
                            "net_direction": "bullish",
                            "net_predicted_pct": 2.0,
                        },
                    },
                }
            )
        return hour, []

    monkeypatch.setattr("internal.council.score_cache.score_universe", fake_score_universe)
    monkeypatch.setattr(srv, "_record_pick_in_learning_loop", lambda *a, **k: None)
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction", lambda *a, **k: None
    )

    picks = srv._ordered_hour_picks(
        subnets, {}, limit=3, **live_feed_kwargs(srv._ordered_hour_picks)
    )
    netuids = [p["netuid"] for p in picks]
    assert netuids[0] == 1
    assert 4 not in netuids
    assert netuids == [1, 3, 2]
