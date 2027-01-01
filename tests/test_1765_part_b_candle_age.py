"""Issue #1765 PR 2a / #1773: candle age in resolver fallback and freshness (no state_vector)."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from internal import freshness
from internal.council import resolver, score_snapshots as snaps


def _candles(count: int, *, newest_age_hours: float, reverse: bool = False):
    now = datetime.now(timezone.utc)
    rows = []
    for i in range(count):
        ts = now - timedelta(hours=newest_age_hours + (count - 1 - i))
        price = 1.0 + i * 0.01
        rows.append(
            {
                "timestamp": ts.isoformat().replace("+00:00", "Z"),
                "open": price,
                "high": price + 0.02,
                "low": price - 0.02,
                "close": price,
                "volume": 100.0 + i,
            }
        )
    if reverse:
        rows.reverse()
    return rows


def test_lookup_horizon_price_string_netuid_uses_int_live_prices(monkeypatch):
    now = datetime.now(timezone.utc)
    resolve_at = now - timedelta(minutes=15)
    monkeypatch.setattr(
        "internal.council.resolver.price_at_resolve_at",
        lambda *args, **kwargs: ("ungradeable", 0.0, {"candles_in_window": 0}),
    )
    status, price, meta = resolver.lookup_horizon_price(
        {"netuid": "1", "reference_price": 1.0},
        resolve_at=resolve_at,
        now=now,
        live_prices={1: 7.0},
    )
    assert status == "ok"
    assert price == 7.0
    assert meta.get("price_source") == "live_oracle"


def test_price_data_freshness_uses_median_candle_age_and_separates_counts(tmp_path):
    cache_path = tmp_path / "price_cache.json"
    now_iso = datetime.now(timezone.utc).isoformat()
    cache = {
        "1": {
            "source": "taomarketcap",
            "fetched_at": now_iso,
            "candles": _candles(3, newest_age_hours=1.0, reverse=True),
        },
        "2": {"source": "taomarketcap", "fetched_at": now_iso, "candles": _candles(3, newest_age_hours=2.0)},
        "3": {"source": "taomarketcap", "fetched_at": now_iso, "candles": _candles(3, newest_age_hours=20.0)},
        "4": {"source": "synthetic", "fetched_at": now_iso, "candles": _candles(3, newest_age_hours=0.5)},
        "5": {"source": "unavailable", "fetched_at": now_iso, "candles": []},
        "6": {"source": "taomarketcap", "fetched_at": now_iso, "candles": [{"close": 1.0}]},
        "8": {"source": "geckoterminal", "fetched_at": now_iso, "candles": _candles(2, newest_age_hours=1.0)},
        "107.alpha": 0.05,
    }
    cache_path.write_text(json.dumps(cache), encoding="utf-8")
    meta = freshness.price_data_freshness(str(cache_path))
    assert meta["is_stale"] is False
    assert meta["usable_rows"] == 3
    assert meta["stale_rows"] == 1
    assert meta["unavailable_rows"] == 3
    assert meta["missing_age_rows"] == 1
    assert 1.5 <= meta["median_candle_age_hours"] <= 2.5


def test_price_data_freshness_uses_oldest_valid_close_not_recent_zero(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    monkeypatch.setattr(resolver, "PRICE_CACHE_PATH", str(cache_path))
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    cache = {
        "1": {
            "source": "taomarketcap",
            "fetched_at": now_iso,
            "candles": [
                {"timestamp": (now - timedelta(hours=8)).isoformat(), "close": 99.0},
                {"timestamp": (now - timedelta(hours=1)).isoformat(), "close": 0.0},
            ],
        },
    }
    cache_path.write_text(json.dumps(cache), encoding="utf-8")
    meta = freshness.price_data_freshness(str(cache_path))
    assert meta["is_stale"] is True
    assert meta["usable_rows"] == 1
    assert meta["stale_rows"] == 1
    assert meta["median_candle_age_hours"] >= 7.5
    assert resolver.fetch_prices([]) == {}


def test_price_data_freshness_stale_when_median_old_or_no_usable_rows(tmp_path):
    cache_path = tmp_path / "price_cache.json"
    now_iso = datetime.now(timezone.utc).isoformat()
    cache = {
        "1": {"source": "taomarketcap", "fetched_at": now_iso, "candles": _candles(3, newest_age_hours=1.0)},
        "2": {"source": "taomarketcap", "fetched_at": now_iso, "candles": _candles(3, newest_age_hours=10.0)},
        "3": {"source": "taomarketcap", "fetched_at": now_iso, "candles": _candles(3, newest_age_hours=12.0)},
    }
    cache_path.write_text(json.dumps(cache), encoding="utf-8")
    meta = freshness.price_data_freshness(str(cache_path))
    assert meta["is_stale"] is True
    assert meta["usable_rows"] == 3
    assert meta["stale_rows"] == 2

    cache_path.write_text(
        json.dumps({"1": {"source": "taomarketcap", "fetched_at": now_iso, "candles": []}}),
        encoding="utf-8",
    )
    now_ts = time.time()
    os.utime(cache_path, (now_ts, now_ts))
    empty_meta = freshness.price_data_freshness(str(cache_path))
    assert empty_meta["is_stale"] is True
    assert empty_meta["usable_rows"] == 0
    assert empty_meta["missing_age_rows"] == 1


def test_score_snapshot_cycle_logs_price_candle_age_once(tmp_path, monkeypatch, caplog):
    import json as json_mod
    from internal.council import weights

    soul = tmp_path / "soul_map.json"
    soul.write_text(
        json_mod.dumps(
            {
                "adversarial_state": {
                    "council_weights": {"quant": 1.2, "hype": 0.9, "dark_horse": 1.0, "technical": 1.1}
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(weights, "SOUL_MAP_PATH", str(soul))
    vol = tmp_path / "score_snapshots.json"
    vol.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(snaps, "SCORE_SNAPSHOTS_PATH", str(vol))
    monkeypatch.setattr(snaps, "SCORE_SNAPSHOT_SEED_PATH", str(tmp_path / "no_seed.json"))
    monkeypatch.setattr(
        snaps,
        "write_full_universe_snapshot",
        lambda progress_cb=None, **kw: {"ok": True, "published": True, "count": 0, "path": str(vol)},
    )
    import internal.freshness as fr

    monkeypatch.setattr(
        fr,
        "price_data_freshness",
        lambda: {
            "usable_rows": 2,
            "stale_rows": 1,
            "missing_age_rows": 0,
            "unavailable_rows": 3,
            "median_candle_age_hours": 1.5,
        },
    )

    with caplog.at_level("INFO", logger="internal.council.score_snapshots"):
        caplog.clear()
        snaps.ScoreSnapshotScheduler()._tick_body(reschedule=False)

    age_lines = [r for r in caplog.records if "price candle age:" in r.getMessage()]
    assert len(age_lines) == 1
    assert age_lines[0].getMessage() == (
        "price candle age: usable=2 stale=1 missing_age=0 unavailable=3 median_hours=1.5"
    )
