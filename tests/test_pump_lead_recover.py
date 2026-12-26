"""Quality-first pump_lead backlog recovery (candle grades only)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import internal.indicators.price_fetcher as pf
from internal.learning.pump_lead_recover import (
    grade_pump_lead_at_resolve_candle,
    hydrate_candles_for_resolve,
    recover_overdue_pump_leads,
    sample_quality_ok,
)
from tests.test_price_fetcher_concurrency import _hourly_candles


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def test_sample_quality_rejects_root_and_placeholder_stirring():
    ok, reason = sample_quality_ok(
        {
            "netuid": 0,
            "reference_price": 1.0,
            "pump_phase": "STIRRING",
            "pump_badge": "WARMING UP",
            "signal_snapshot": {"buy_ratio": 0.5, "volume_intensity": 1.0},
        }
    )
    assert ok is False
    assert "root" in reason or "invalid" in reason

    ok2, reason2 = sample_quality_ok(
        {
            "netuid": 28,
            "reference_price": 0.01,
            "pump_phase": "STIRRING",
            "pump_badge": "WARMING UP",
            "pump_claim": "STIRRING",
            "signal_snapshot": {"buy_ratio": 0.5, "volume_intensity": 1.0, "triad_strength": "WATCH"},
        }
    )
    assert ok2 is False
    assert "placeholder" in reason2 or "weak" in reason2


def test_sample_quality_accepts_building_with_flow():
    ok, _ = sample_quality_ok(
        {
            "netuid": 54,
            "reference_price": 0.02,
            "pump_phase": "ACCUMULATING",
            "pump_badge": "BUILDING",
            "pump_claim": "ACCUMULATING",
            "signal_snapshot": {
                "buy_ratio": 0.68,
                "volume_intensity": 0.4,
                "triad_strength": "BUILDING",
                "triad": {"inflow_quiet_load": True, "buy_pressure": True, "price_coil": False},
            },
        }
    )
    assert ok is True


def test_candle_grade_hit(tmp_path, monkeypatch):
    resolve_at = datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc)
    created = resolve_at - timedelta(hours=1)
    candles = []
    for i in range(-10, 11):
        ts = resolve_at + timedelta(minutes=i)
        candles.append(
            {
                "timestamp": _iso(ts),
                "close": 0.012,  # +20% vs ref 0.01
                "volume": 100,
            }
        )
    cache = {"54": {"candles": candles}}

    pred = {
        "id": "abc",
        "netuid": 54,
        "pick_source": "pump_lead",
        "reference_price": 0.01,
        "predicted_pct": 2.0,
        "pump_phase": "ACCUMULATING",
        "pump_badge": "BUILDING",
        "pump_claim": "ACCUMULATING",
        "created_at": _iso(created),
        "resolve_at": _iso(resolve_at),
        "status": "pending",
        "signal_snapshot": {"buy_ratio": 0.7, "volume_intensity": 0.5, "triad_strength": "STRONG"},
    }
    out = grade_pump_lead_at_resolve_candle(
        pred, now=resolve_at + timedelta(hours=3), cache=cache
    )
    assert out["status"] == "resolved"
    assert out["correct"] is True
    assert out["outcome"] == "hit"
    assert out["sample_quality"] == "high"
    assert out["price_source"] in {"vwap", "median", "median_no_volume"}


def test_recover_rejects_without_inventing_live_price(tmp_path, monkeypatch):
    pred_path = tmp_path / "predictions.json"
    resolve_at = datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc)
    pred_path.write_text(
        json.dumps(
            {
                "predictions": [
                    {
                        "id": "junk",
                        "netuid": 0,
                        "pick_source": "pump_lead",
                        "reference_price": 1.0,
                        "predicted_pct": 2.0,
                        "pump_phase": "STIRRING",
                        "pump_badge": "WARMING UP",
                        "pump_claim": "STIRRING",
                        "created_at": _iso(resolve_at - timedelta(hours=1)),
                        "resolve_at": _iso(resolve_at),
                        "status": "pending",
                        "signal_snapshot": {"buy_ratio": 0.5, "volume_intensity": 1.0},
                    }
                ],
                "resolved": [],
                "stats": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("internal.learning.pump_lead_recover.PREDICTIONS_PATH", str(pred_path))

    summary = recover_overdue_pump_leads(
        path=str(pred_path), dry_run=False, hydrate=False
    )
    assert summary["graded"] == 0
    assert summary["rejected_ungradeable"] == 1
    data = json.loads(Path(pred_path).read_text(encoding="utf-8"))
    assert data["predictions"] == []
    assert data["resolved"][0]["outcome"] == "ungradeable"
    assert data["resolved"][0].get("actual_pct") is None


def test_hydrate_skips_when_window_ready(tmp_path, monkeypatch):
    resolve_at = datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc)
    cache_path = tmp_path / "price_cache.json"
    candles = []
    for i in range(-10, 11):
        ts = resolve_at + timedelta(minutes=i)
        candles.append({"timestamp": _iso(ts), "close": 0.02, "volume": 10})
    cache_path.write_text(
        json.dumps({"54": {"candles": candles, "cached_at": 1e12, "source": "test"}}),
        encoding="utf-8",
    )
    calls = {"n": 0}

    def _boom(*_a, **_k):
        calls["n"] += 1
        raise AssertionError("should not fetch when ready")

    monkeypatch.setattr(
        "internal.indicators.price_fetcher.fetch_ohlcv",
        _boom,
    )
    out = hydrate_candles_for_resolve(54, resolve_at, cache_path=str(cache_path))
    assert out["ready"] is True
    assert out["hydrated"] is False
    assert calls["n"] == 0


def test_hydrate_ignore_ttl_preserves_cached_at_under_lock(tmp_path, monkeypatch):
    resolve_at = datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc)
    cache_path = tmp_path / "price_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "54": {"candles": [], "cached_at": 1e12, "source": "test"},
                "9": {"candles": [{"close": 9.0}], "cached_at": 1e12, "source": "test"},
            }
        ),
        encoding="utf-8",
    )
    seen = {}

    def fake_fetch(subnet_id, **_kwargs):
        saved = json.loads(cache_path.read_text(encoding="utf-8"))
        seen["cached_at"] = saved[str(subnet_id)]["cached_at"]
        seen["kept_sibling"] = "9" in saved
        return pf.OhlcvFetchOutcome(
            candles=_hourly_candles(48),
            cache_key=str(subnet_id),
            source="taomarketcap_derived",
            dispatched=True,
        )

    monkeypatch.setattr(
        "internal.indicators.price_fetcher._fetch_ohlcv_and_maybe_write",
        fake_fetch,
    )
    out = hydrate_candles_for_resolve(54, resolve_at, cache_path=str(cache_path))
    assert out["hydrated"] is True
    assert seen["cached_at"] == 1e12
    assert seen["kept_sibling"] is True


def test_pump_hydrate_ignore_ttl_on_ttl_fresh_incomplete_row(tmp_path, monkeypatch):
    """Mutation M2: pump hydrate must use ignore_ttl=True for TTL-fresh incomplete rows."""
    resolve_at = datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc)
    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "pairs.json"
    pairs_path.write_text(
        json.dumps({"54": {"taomarketcap": {"netuid": 54}}}),
        encoding="utf-8",
    )
    cache_path.write_text(
        json.dumps(
            {
                "54": {
                    "source": "taomarketcap_derived",
                    "cached_at": time.time(),
                    "candles": [],
                }
            }
        ),
        encoding="utf-8",
    )
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", str(pairs_path))
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda uid, **_k: (tmc_calls.append(str(uid)) or _hourly_candles(48)),
    )
    monkeypatch.setattr(
        pf,
        "_fetch_rpc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc")),
    )
    out = hydrate_candles_for_resolve(54, resolve_at, cache_path=str(cache_path))
    assert out["hydrated"] is True
    assert tmc_calls == ["54"]


def test_hydrate_live_prices_off_not_hydrated(tmp_path, monkeypatch):
    resolve_at = datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc)
    cache_path = tmp_path / "price_cache.json"
    cache_path.write_text(
        json.dumps({"54": {"candles": [], "cached_at": 1e12, "source": "test"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", False)
    out = hydrate_candles_for_resolve(54, resolve_at, cache_path=str(cache_path))
    assert out["hydrated"] is False
    assert out["reason"] == "fetch_skipped"


def test_hydrate_then_recover_grades(tmp_path, monkeypatch):
    resolve_at = datetime(2026, 7, 23, 1, 0, tzinfo=timezone.utc)
    created = resolve_at - timedelta(hours=1)
    pred_path = tmp_path / "predictions.json"
    cache_path = tmp_path / "price_cache.json"
    cache_path.write_text(json.dumps({}), encoding="utf-8")

    candles = []
    for i in range(-10, 11):
        ts = resolve_at + timedelta(minutes=i)
        candles.append({"timestamp": _iso(ts), "close": 0.012, "volume": 100})

    def fake_fetch(subnet_id, **_kwargs):
        data = {
            str(subnet_id): {
                "candles": candles,
                "cached_at": 1e12,
                "source": "test",
            }
        }
        cache_path.write_text(json.dumps(data), encoding="utf-8")
        return pf.OhlcvFetchOutcome(
            candles=candles,
            cache_key=str(subnet_id),
            source="test",
            dispatched=True,
        )

    monkeypatch.setattr(
        "internal.indicators.price_fetcher._fetch_ohlcv_and_maybe_write",
        fake_fetch,
    )
    monkeypatch.setattr(
        "internal.learning.pump_lead_recover.PRICE_CACHE_PATH", str(cache_path)
    )
    monkeypatch.setattr(
        "internal.council.price_reference.PRICE_CACHE_PATH", str(cache_path)
    )

    pred_path.write_text(
        json.dumps(
            {
                "predictions": [
                    {
                        "id": "good",
                        "netuid": 54,
                        "pick_source": "pump_lead",
                        "reference_price": 0.01,
                        "predicted_pct": 2.0,
                        "pump_phase": "ACCUMULATING",
                        "pump_badge": "BUILDING",
                        "pump_claim": "ACCUMULATING",
                        "created_at": _iso(created),
                        "resolve_at": _iso(resolve_at),
                        "status": "pending",
                        "signal_snapshot": {
                            "buy_ratio": 0.7,
                            "volume_intensity": 0.5,
                            "triad_strength": "STRONG",
                        },
                    }
                ],
                "resolved": [],
                "stats": {},
            }
        ),
        encoding="utf-8",
    )

    summary = recover_overdue_pump_leads(
        path=str(pred_path), dry_run=False, hydrate=True
    )
    assert summary["hydrate"]["attempted"] == 1
    assert summary["hydrate"]["ready"] == 1
    assert summary["graded"] == 1
    assert summary["hits"] == 1
    data = json.loads(pred_path.read_text(encoding="utf-8"))
    assert data["resolved"][0]["correct"] is True
    assert data["resolved"][0]["graded_via"] == "pump_lead_candle_recover"
    assert data["resolved"][0]["horizon_outcomes"]["1h"]["hit"] is True
