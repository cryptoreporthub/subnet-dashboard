"""Issue #1765 PR1 — price cache preserve-on-failure, gecko sort, worker refresher (red-first)."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import internal.indicators.price_fetcher as pf
from internal.indicators.price_fetcher import _fetch_geckoterminal_ohlcv
from tests.test_price_fetcher_concurrency import _forbid_network_fallback, _tmc_only_pairs


def _hourly_candles(n: int, *, start: datetime | None = None) -> list[dict]:
    base = start or datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    out: list[dict] = []
    for i in range(n):
        ts = (base + timedelta(hours=i)).isoformat()
        c = 1.0 + i * 0.01
        out.append(
            {
                "timestamp": ts,
                "open": c,
                "high": c,
                "low": c,
                "close": c,
                "volume": 100.0,
            }
        )
    return out


def _stub_all_sources_fail(monkeypatch):
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)

    def _boom(*_a, **_k):
        raise RuntimeError("all sources down")

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", _boom)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", _boom)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _boom)


def test_fetch_ohlcv_preserves_good_taomarketcap_on_source_failure(tmp_path, monkeypatch):
    """Failed refresh must keep candles and not bump cached_at / fetched_at."""
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "42")
    fetched_at = "2026-01-01T12:00:00+00:00"
    cached_at = 1_700_000_000.0
    before = {
        "42": {
            "source": "taomarketcap",
            "cached_at": cached_at,
            "fetched_at": fetched_at,
            "candles": _hourly_candles(35),
        }
    }
    cache.write_text(json.dumps(before), encoding="utf-8")
    _stub_all_sources_fail(monkeypatch)

    pf.fetch_ohlcv("42", cache_path=str(cache), pairs_path=pairs, use_cache=True)

    after = json.loads(cache.read_text(encoding="utf-8"))
    row = after["42"]
    assert row["source"] == "taomarketcap"
    assert len(row["candles"]) == 35
    assert row["candles"][0]["timestamp"] == before["42"]["candles"][0]["timestamp"]
    assert row["cached_at"] == cached_at
    assert row["fetched_at"] == fetched_at
    assert row.get("last_error") or row.get("last_attempt_at")


def test_fetch_ohlcv_does_not_preserve_synthetic_on_source_failure(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "9")
    cache.write_text(
        json.dumps(
            {
                "9": {
                    "source": "synthetic",
                    "cached_at": time.time(),
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    _stub_all_sources_fail(monkeypatch)
    pf.fetch_ohlcv("9", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = json.loads(cache.read_text(encoding="utf-8"))["9"]
    assert row["source"] == "unavailable"
    assert row["candles"] == []


def test_fetch_ohlcv_does_not_preserve_untaged_legacy_gecko_on_failure(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps({"11": {"geckoterminal": {"network": "bittensor", "pool": "0-1"}}}),
        encoding="utf-8",
    )
    cache.write_text(
        json.dumps(
            {
                "11": {
                    "source": "geckoterminal",
                    "cached_at": time.time(),
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    _stub_all_sources_fail(monkeypatch)
    pf.fetch_ohlcv("11", cache_path=str(cache), pairs_path=str(pairs_path), use_cache=True)
    row = json.loads(cache.read_text(encoding="utf-8"))["11"]
    assert row["source"] == "unavailable"
    assert row["candles"] == []


def test_fetch_ohlcv_cache_hit_tolerates_cached_at_none(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "3")
    cache.write_text(
        json.dumps(
            {
                "3": {
                    "source": "taomarketcap",
                    "cached_at": None,
                    "fetched_at": pf._now_iso(),
                    "candles": _hourly_candles(35),
                }
            }
        ),
        encoding="utf-8",
    )
    forbidden = _forbid_network_fallback(monkeypatch)
    candles = pf.fetch_ohlcv("3", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert len(candles) == 35
    assert forbidden == []


def test_fetch_geckoterminal_ohlcv_sorts_newest_first_payload_ascending(monkeypatch):
    import requests

    older_ts = 1704067200
    newer_ts = 1704153600

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "data": {
                    "attributes": {
                        "ohlcv_list": [
                            [newer_ts, 2.0, 2.0, 2.0, 2.0, 10.0],
                            [older_ts, 1.0, 1.0, 1.0, 1.0, 10.0],
                        ]
                    }
                }
            }

    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp())
    candles = _fetch_geckoterminal_ohlcv("bittensor", "0-5", days=1)
    stamps = [c["timestamp"] for c in candles]
    assert stamps == sorted(stamps)
    assert candles[0]["close"] == 1.0
    assert candles[-1]["close"] == 2.0


def test_price_cache_refresher_rejects_overlapping_cycles():
    from internal.indicators import price_cache_refresher as pcr

    barrier = threading.Barrier(2, timeout=5)
    started = threading.Event()
    results: list[bool] = []

    def slow_cycle():
        started.set()
        barrier.wait()
        time.sleep(0.2)

    t1 = threading.Thread(target=lambda: results.append(pcr.run_refresh_cycle(fetcher=slow_cycle)))
    t2 = threading.Thread(target=lambda: results.append(pcr.run_refresh_cycle(fetcher=slow_cycle)))
    t1.start()
    assert started.wait(timeout=5)
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert False in results, "second cycle must be skipped while first runs"
    assert True in results


def test_price_cache_refresher_batches_netuids_in_one_locked_write(tmp_path, monkeypatch):
    from internal.indicators import price_cache_refresher as pcr

    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps({str(n): {"taomarketcap_netuid": str(n)} for n in (1, 2, 3)}),
        encoding="utf-8",
    )
    lock_calls: list[int] = []

    real_update = pf.update_price_cache

    def counting_update(path, mutate, **kwargs):
        lock_calls.append(1)
        return real_update(path, mutate, **kwargs)

    monkeypatch.setattr(pf, "update_price_cache", counting_update)

    def fake_fetch(netuid, **_k):
        return _hourly_candles(35)

    monkeypatch.setattr(pcr, "_fetch_ohlcv_for_refresher", fake_fetch)

    stats = pcr.run_refresh_cycle(
        cache_path=str(cache_path),
        pairs_path=str(pairs_path),
        netuids=["1", "2", "3"],
        batch_size=3,
    )
    assert stats["updated"] >= 3
    assert len(lock_calls) == 1, "batched refresh should take one locked write per batch"