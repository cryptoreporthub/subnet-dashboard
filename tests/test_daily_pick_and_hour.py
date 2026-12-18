import json
import os
import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from internal.council import daily_pick_engine
from internal.council.publish_gate import publish_gate_fraction
import server
from server import app
from tests.fail_closed_testutil import stub_ok_council_publish_feed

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
            "reference_price": 0.05,
        },
    }


def _stub_recorders(monkeypatch):
    """The real recorders write runtime state under data/, so tests replace them."""
    monkeypatch.setattr("internal.learning.prediction_loop.record_pick_prediction", lambda *a, **k: None)
    monkeypatch.setattr("internal.learning.prediction_loop.record_hold_decision", lambda *a, **k: None)


def seed_today(monkeypatch, final_confidence, force=False):
    """Run the real publish path (gates, upsert, save) with a fixed scorer.

    select_daily_pick is stubbed because the real scorer depends on runtime
    state under data/ for its output.
    """
    monkeypatch.setattr(daily_pick_engine, "select_daily_pick", lambda subnets, ctx, **_kw: _scored_pick(final_confidence))
    _stub_recorders(monkeypatch)
    return daily_pick_engine.get_or_create_today_pick(SUBNETS, {}, force=force, feed_source="taomarketcap")


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture(autouse=True)
def isolated_daily_picks(tmp_path, monkeypatch):
    """Keep daily-pick persistence out of the repo data directory.

    /api/daily-pick only reads a stored pick, so seed today's published pick.
    """
    # $DAILY_PICKS_PATH outranks the module default in daily_picks_path(), so clear it.
    monkeypatch.delenv("DAILY_PICKS_PATH", raising=False)
    monkeypatch.setattr(daily_pick_engine, "DAILY_PICKS_PATH", str(tmp_path / "daily_picks.json"))
    # A timed-out first read leaves a shared flight that later tests would join. The flight's
    # worker keeps running in _PICK_READ_EXECUTOR, which has two workers; that limit is not reset here.
    monkeypatch.setattr(server, "_DAILY_PICK_FLIGHT", None)
    monkeypatch.setattr(server, "_DAILY_PICK_STASH", {})
    # server imports these inside the enrich functions, so patch the source modules.
    # The live versions call TaoMarketCap and write data/*.db.
    monkeypatch.setattr("internal.subnet_names.refresh_daily_pick_names", lambda payload: payload)
    monkeypatch.setattr("internal.learning.dpick_copy.attach_brief_to_daily_pick", lambda payload: payload)
    stub_ok_council_publish_feed(monkeypatch, SUBNETS)
    published = seed_today(monkeypatch, 0.80)
    assert published["action"] != "HOLD" and published["pick"], "seed must publish a pick"
    yield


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
    date_before = datetime.now(timezone.utc).date().isoformat()
    response = client.get("/api/daily-pick")
    date_after = datetime.now(timezone.utc).date().isoformat()
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "date" in data
    assert "timestamp_utc" in data
    assert "action" in data
    assert "regime" in data
    assert "rotation_summary" in data

    assert data["action"] != "HOLD"
    assert data["pick"] is not None
    assert data["date"] in {date_before, date_after}
    assert "subnet" in data["pick"]
    assert isinstance(data["pick"]["subnet"], dict)
    assert data["pick"]["subnet"].get("netuid") == 1
    assert "final_confidence" in data["pick"]
    confidence = data["pick"]["final_confidence"]
    assert isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
    assert confidence == pytest.approx(0.80), "endpoint must serve the stored pick, not a recomputed one"


def test_daily_pick_hold_exposes_candidate_not_published(client, monkeypatch):
    """HOLD must not invent a BUY; candidate is display-only under the audit gate."""
    held = seed_today(monkeypatch, max(0.0, publish_gate_fraction() - 0.1), force=True)
    assert held["action"] == "HOLD", "seed must be a HOLD or this test is vacuous"
    data = client.get("/api/daily-pick").json()
    assert data["status"] == "ok"
    assert data["action"] == "HOLD"
    assert isinstance(data["reason"], str) and data["reason"].strip()
    assert data["pick"] is None
    cand = data["candidate"]
    assert isinstance(cand, dict)
    assert isinstance(cand["final_confidence"], (int, float)) and not isinstance(cand["final_confidence"], bool)
    assert float(cand["final_confidence"]) < publish_gate_fraction()
    assert isinstance(cand["subnet"], dict)
    assert cand["subnet"].get("netuid") == 1


def test_daily_pick_publishes_at_exactly_the_gate(client, monkeypatch):
    published = seed_today(monkeypatch, publish_gate_fraction(), force=True)
    assert published["action"] != "HOLD"
    assert published["pick"] is not None
    assert published["pick"]["final_confidence"] == pytest.approx(publish_gate_fraction())
    assert published["candidate"] is None
    assert published["reason"] is None
    served = client.get("/api/daily-pick").json()
    assert served["action"] != "HOLD"
    assert served["pick"] is not None
    assert served["pick"]["final_confidence"] == pytest.approx(publish_gate_fraction())


def test_daily_pick_holds_just_below_the_gate(client, monkeypatch):
    held = seed_today(monkeypatch, publish_gate_fraction() - 0.01, force=True)
    assert held["action"] == "HOLD"
    assert held["pick"] is None
    assert isinstance(held["candidate"], dict)
    served = client.get("/api/daily-pick").json()
    assert served["action"] == "HOLD"
    assert served["pick"] is None


def test_daily_pick_yesterday_only_store_is_pending(client):
    yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    record = {"status": "ok", "date": yesterday, "action": "long", "pick": _scored_pick(0.80), "candidate": None}
    with open(daily_pick_engine.DAILY_PICKS_PATH, "w") as f:
        json.dump([record], f)
    data = client.get("/api/daily-pick").json()
    assert data["status"] == "pending"
    assert data["action"] == "HOLD"
    assert data["pick"] is None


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
    assert isinstance(data["reason"], str) and data["reason"].strip()
    assert data["date"] in {date_before, date_after}


def test_daily_pick_never_publishes_root(client, monkeypatch):
    """Root (netuid 0) must never be published, even when a scorer favours it."""

    def pick_highest_volume(subnets, ctx, **_kw):
        top = max(subnets, key=lambda s: s["volume"])
        pick = _scored_pick(0.80)
        pick["subnet"] = {k: top[k] for k in ("netuid", "name", "symbol")}
        return pick

    monkeypatch.setattr(daily_pick_engine, "select_daily_pick", pick_highest_volume)
    _stub_recorders(monkeypatch)
    published = daily_pick_engine.get_or_create_today_pick(SUBNETS, {}, force=True, feed_source="taomarketcap")
    assert published["action"] != "HOLD" and published["pick"], "Apex must be published once Root is filtered"
    assert published["pick"]["subnet"]["netuid"] != 0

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


def test_daily_pick_root_never_surfaces_on_hold_path(client, monkeypatch):
    """Root must not reach a HOLD candidate. tradable_subnets filters Root before scoring, so the scorer
    never sees it. Only the HOLD output is checked here."""

    def pick_highest_volume(subnets, ctx, **_kw):
        top = max(subnets, key=lambda s: s["volume"])
        pick = _scored_pick(0.10)
        pick["subnet"] = {k: top[k] for k in ("netuid", "name", "symbol")}
        return pick

    monkeypatch.setattr(daily_pick_engine, "select_daily_pick", pick_highest_volume)
    _stub_recorders(monkeypatch)
    held = daily_pick_engine.get_or_create_today_pick(SUBNETS, {}, force=True, feed_source="taomarketcap")
    assert held["action"] == "HOLD", "seed must be a HOLD or this test is vacuous"
    data = client.get("/api/daily-pick").json()
    assert data["action"] == "HOLD"
    assert data["pick"] is None
    assert isinstance(held["candidate"], dict), "HOLD must carry a candidate for display"
    assert isinstance(data.get("candidate"), dict), "endpoint must carry the HOLD candidate"
    for block in (held["candidate"], data["candidate"]):
        netuid = block["subnet"].get("netuid")
        assert netuid is not None and netuid not in (0, "0")
        assert str(block["subnet"].get("name", "")).lower() != "root"


def test_daily_pick_is_deterministic_and_cached(client):
    r1 = client.get("/api/daily-pick").json()
    r2 = client.get("/api/daily-pick").json()
    assert r1["status"] == "ok"
    assert r1["pick"] is not None
    assert r1["pick"] == r2["pick"]
    assert r1["date"] == r2["date"]
    assert r1["action"] == r2["action"]
    assert r1["timestamp_utc"] == r2["timestamp_utc"]


def test_daily_pick_engine_handles_empty_subnets(monkeypatch):
    _stub_recorders(monkeypatch)
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(daily_pick_engine, "DAILY_PICKS_PATH", os.path.join(tmp, "daily_picks.json"))
        payload = daily_pick_engine.get_or_create_today_pick([], {})
        assert payload["action"] == "HOLD"
        assert payload["pick"] is None
        assert "No subnets available" in payload["reason"]
        assert payload["regime"] == "neutral"


def test_load_past_picks_limit(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "daily_picks.json")
        monkeypatch.setattr(daily_pick_engine, "DAILY_PICKS_PATH", path)
        records = [{"date": f"2026-06-{20 + i:02d}"} for i in range(5)]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(records, fh)
        assert len(daily_pick_engine.load_past_picks(limit=3)) == 3
