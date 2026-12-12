import json
import os
import tempfile
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from internal.council import daily_pick_engine
from internal.council.publish_gate import publish_gate_fraction
from server import app

SUBNETS = [
    {"netuid": 0, "name": "Root", "symbol": "TAO", "price": 1.0, "volume": 1_000_000},
    {"netuid": 1, "name": "Apex", "symbol": "APEX", "price": 0.05, "volume": 500_000},
]


def _scored_pick(final_confidence):
    return {
        "subnet": {"netuid": 1, "name": "Apex", "symbol": "APEX"},
        "score": 70.0,
        "confidence": final_confidence,
        "final_confidence": final_confidence,
        "action": "long",
        "expert_contributions": {},
        "scenario_tags": {},
        "audit": {"approved": True, "concerns": [], "adjusted_confidence": final_confidence},
        "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 1.0},
        "prediction": {
            "statement": "predicted to move +1.0% within 24 hours",
            "horizon_hours": 24,
        },
    }


def seed_today(monkeypatch, final_confidence, force=False):
    """Run the real publish path (gates, upsert, save) with a fixed scorer.

    select_daily_pick, record_pick_prediction and record_hold_decision are
    stubbed because the real ones write runtime state under data/ and depend on
    it for their output.
    """
    monkeypatch.setattr(daily_pick_engine, "select_daily_pick", lambda subnets, ctx: _scored_pick(final_confidence))
    monkeypatch.setattr("internal.learning.prediction_loop.record_pick_prediction", lambda *a, **k: None)
    monkeypatch.setattr("internal.learning.prediction_loop.record_hold_decision", lambda *a, **k: None)
    return daily_pick_engine.get_or_create_today_pick(SUBNETS, {}, force=force)


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def isolated_daily_picks(tmp_path, monkeypatch):
    """Keep daily-pick persistence out of the repo data directory.

    /api/daily-pick only reads a stored pick, so seed today's published pick.
    """
    original_path = daily_pick_engine.DAILY_PICKS_PATH
    # $DAILY_PICKS_PATH outranks the module default in daily_picks_path(), so clear it.
    monkeypatch.delenv("DAILY_PICKS_PATH", raising=False)
    daily_pick_engine.DAILY_PICKS_PATH = str(tmp_path / "daily_picks.json")
    published = seed_today(monkeypatch, 0.80)
    assert published["action"] != "HOLD" and published["pick"], "seed must publish a pick"
    yield
    daily_pick_engine.DAILY_PICKS_PATH = original_path


def test_top_pick_hour_returns_picks_list(client):
    response = client.get("/api/top-pick/hour")
    assert response.status_code == 200
    data = response.json()
    assert isinstance(data, dict), "response must be an object, not a bare list"
    assert "picks" in data
    assert isinstance(data["picks"], list)
    assert len(data["picks"]) <= 3

    for pick in data["picks"]:
        assert "subnet" in pick
        assert set(pick["subnet"].keys()) >= {"netuid", "name", "symbol"}
        assert "score" in pick
        assert "confidence" in pick
        assert "expert_contributions" in pick
        assert "scenario_tags" in pick
        assert "signals" in pick
        assert isinstance(pick["signals"], dict)
        # Market snapshot metrics OR scored signal_impact payload
        if "impacts" not in pick["signals"]:
            assert set(pick["signals"].keys()) >= {
                "price_change_24h",
                "price_change_7d",
                "emission",
                "apy",
                "volume",
            }
        assert pick.get("action") in ("long", "HOLD")
        if str(pick.get("action") or "").upper() == "HOLD":
            assert pick.get("hold_reason") or pick.get("scenario_tags", {}).get("fallback")


def test_daily_pick_returns_structured_payload(client):
    response = client.get("/api/daily-pick")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "date" in data
    assert "timestamp_utc" in data
    assert "action" in data
    assert "regime" in data
    assert "rotation_summary" in data

    if data["action"] == "HOLD":
        assert data["pick"] is None
        assert "reason" in data
        # Candidate may be attached for display when a live score exists
        if data.get("candidate") is not None:
            assert "subnet" in data["candidate"]
            assert "final_confidence" in data["candidate"]
    else:
        assert data["pick"] is not None
        assert "subnet" in data["pick"]
        assert "final_confidence" in data["pick"]


def test_daily_pick_hold_exposes_candidate_not_published(client, monkeypatch):
    """HOLD must not invent a BUY; candidate is display-only under the audit gate."""
    held = seed_today(monkeypatch, max(0.0, publish_gate_fraction() - 0.1), force=True)
    assert held["action"] == "HOLD", "seed must be a HOLD or this test is vacuous"
    data = client.get("/api/daily-pick").json()
    assert data["status"] == "ok"
    assert data["action"] == "HOLD"
    assert data["pick"] is None
    cand = data["candidate"]
    assert float(cand["final_confidence"]) < publish_gate_fraction()
    assert "subnet" in cand


def test_daily_pick_pending_hold_when_no_pick_stored(client):
    with open(daily_pick_engine.DAILY_PICKS_PATH, "w") as f:
        json.dump([], f)
    date_before = datetime.now(timezone.utc).date().isoformat()
    response = client.get("/api/daily-pick")
    date_after = datetime.now(timezone.utc).date().isoformat()
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "pending"
    assert data["action"] == "HOLD"
    assert data["pick"] is None
    assert data.get("candidate") is None
    assert isinstance(data["reason"], str) and data["reason"]
    assert data["date"] in {date_before, date_after}


def test_daily_pick_never_publishes_root(client, monkeypatch):
    """A scorer that favours Root (highest volume) must never see or publish it."""

    seen = []

    def pick_highest_volume(subnets, ctx):
        seen.extend(s["netuid"] for s in subnets)
        top = max(subnets, key=lambda s: s["volume"])
        pick = _scored_pick(0.80)
        pick["subnet"] = {k: top[k] for k in ("netuid", "name", "symbol")}
        return pick

    monkeypatch.setattr(daily_pick_engine, "select_daily_pick", pick_highest_volume)
    monkeypatch.setattr("internal.learning.prediction_loop.record_pick_prediction", lambda *a, **k: None)
    monkeypatch.setattr("internal.learning.prediction_loop.record_hold_decision", lambda *a, **k: None)
    published = daily_pick_engine.get_or_create_today_pick(SUBNETS, {}, force=True)
    assert published["pick"]["subnet"]["netuid"] != 0
    assert 0 not in seen, "the scorer must never receive Root"

    data = client.get("/api/daily-pick").json()
    assert data["status"] == "ok"
    assert data["pick"] is not None, "Apex must be published once Root is filtered"
    for key in ("pick", "candidate"):
        block = data.get(key)
        if not isinstance(block, dict):
            continue
        sn = block.get("subnet") or {}
        assert sn.get("netuid") not in (0, "0")
        assert str(sn.get("name") or "").lower() != "root"
    if data.get("pick") and isinstance(data["pick"], dict):
        pred = data["pick"].get("prediction")
        assert isinstance(pred, dict)
        assert "statement" in pred
        assert pred.get("horizon_hours", 0) == 24


def test_daily_pick_is_deterministic_and_cached(client):
    r1 = client.get("/api/daily-pick").json()
    r2 = client.get("/api/daily-pick").json()
    assert r1["status"] == "ok"
    assert r1["pick"] is not None
    assert r1["date"] == r2["date"]
    assert r1["action"] == r2["action"]
    assert r1["timestamp_utc"] == r2["timestamp_utc"]


def test_daily_pick_engine_handles_empty_subnets(monkeypatch):
    monkeypatch.setattr("internal.learning.prediction_loop.record_hold_decision", lambda *a, **k: None)
    with tempfile.TemporaryDirectory() as tmp:
        daily_pick_engine.DAILY_PICKS_PATH = os.path.join(tmp, "daily_picks.json")
        payload = daily_pick_engine.get_or_create_today_pick([], {})
        assert payload["action"] == "HOLD"
        assert payload["pick"] is None
        assert "No subnets available" in payload["reason"]
        assert payload["regime"] == "neutral"


def test_load_past_picks_limit():
    with tempfile.TemporaryDirectory() as tmp:
        daily_pick_engine.DAILY_PICKS_PATH = os.path.join(tmp, "daily_picks.json")
        records = [{"date": f"2026-06-{20 + i:02d}"} for i in range(5)]
        daily_pick_engine._save(records)
        assert len(daily_pick_engine.load_past_picks(limit=3)) == 3
