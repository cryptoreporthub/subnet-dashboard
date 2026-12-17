"""Daily pick regen hands the full tradable universe to select_daily_pick."""

from internal.council import daily_pick_engine


def test_regen_calls_select_on_full_universe(monkeypatch, tmp_path):
    path = str(tmp_path / "daily_picks.json")
    daily_pick_engine.DAILY_PICKS_PATH = path
    today = daily_pick_engine._today_str()

    stale = {
        "status": "ok",
        "date": today,
        "action": "HOLD",
        "pick": None,
        "candidate": {
            "subnet": {"netuid": 78, "name": "SN78"},
            "audit": {"concerns": ["Missing critical field: price"]},
        },
    }
    import json

    with open(path, "w") as f:
        json.dump([stale], f)

    select_args = {}

    def _fake_select(subnets, ctx, **_kw):
        select_args["netuids"] = [s.get("netuid") for s in subnets]
        return {
            "subnet": {"netuid": 40, "name": "Chunking"},
            "final_confidence": 0.52,
            "action": "long",
            "audit": {"approved": True, "concerns": []},
            "prediction": {"reference_price": 1.0},
            "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 2.0},
        }

    monkeypatch.setattr(daily_pick_engine, "select_daily_pick", _fake_select)
    monkeypatch.setattr(daily_pick_engine, "classify_regime", lambda ctx: "neutral")
    monkeypatch.setattr(daily_pick_engine, "get_rotation_summary", lambda s: {})
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction",
        lambda *a, **k: {"id": "p1"},
    )

    full = [{"netuid": i, "name": f"SN{i}", "price": 1.0, "marketcap_rank": i} for i in range(1, 60)]
    hydrated = [{"netuid": 78, "name": "SN78", "price": 1.0, "marketcap_rank": 78}]
    out = daily_pick_engine.get_or_create_today_pick(hydrated + full, {}, force=False, feed_source="taomarketcap")

    assert sorted(select_args["netuids"]) == sorted(s["netuid"] for s in hydrated + full)
    assert out["action"] == "long"
    assert (out.get("pick") or {}).get("subnet", {}).get("netuid") == 40
