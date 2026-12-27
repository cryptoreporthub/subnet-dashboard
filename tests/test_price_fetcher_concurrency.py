"""Price-cache lost-update and negative-cache TTL."""

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import internal.indicators.price_fetcher as pf
from internal.indicators import price_cache_refresher as pcr
from internal.store import soul_map_io
def _hourly_candles(n: int, *, start: datetime | None = None):
    base = start or datetime(2026, 1, 1, tzinfo=timezone.utc)
    return [
        {"timestamp": (base + timedelta(hours=i)).isoformat(), "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0 + i * 0.01, "volume": 100.0}
        for i in range(n)
    ]


def _write_cache(path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _read_row(path, key: str) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))[str(key)]


def _raise_429(retry_after: str = "120"):
    def _fn(*_a, **_k):
        resp = requests.Response()
        resp.status_code = 429
        resp.headers["Retry-After"] = retry_after
        raise requests.HTTPError("429", response=resp)

    return _fn


def _gecko_tmc_pairs(tmp_path, netuid: str = "20") -> str:
    p = tmp_path / "price_pairs.json"
    p.write_text(
        json.dumps(
            {
                str(netuid): {
                    "geckoterminal": {"network": "bittensor", "pool": "0-1", "base_is_alpha": True, "price_token": "base"},
                    "taomarketcap_netuid": str(netuid),
                }
            }
        )
    )
    return str(p)


def _forbid_network_fallback(monkeypatch):
    """Stub the fallback sources; the returned list records any call (fetch_ohlcv swallows the raise)."""
    forbidden = []

    def _boom(*_a, **_k):
        forbidden.append(1)
        raise AssertionError("unexpected network fallback")

    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", _boom)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _boom)
    return forbidden


def _tmc_only_pairs(tmp_path, *netuids):
    """Pairs file with no geckoterminal mapping, so taomarketcap is the first source."""
    path = tmp_path / "price_pairs.json"
    path.write_text(json.dumps({n: {"taomarketcap_netuid": n} for n in netuids}))
    return str(path)


def test_concurrent_fetches_keep_both_subnet_keys(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    pairs_path = _tmc_only_pairs(tmp_path, "1", "2")
    from internal.file_utils import safe_write_json as real_safe_write_json

    def slow_safe(path, data, **kwargs):
        time.sleep(0.05)
        return real_safe_write_json(path, data, **kwargs)

    monkeypatch.setattr("internal.file_utils.safe_write_json", slow_safe)
    pairs = json.loads(Path(pairs_path).read_text())
    for netuid in ("1", "2"):
        assert pf._price_sources_for_subnet(netuid, pairs)[0]["source"] == "taomarketcap"
    started = threading.Barrier(2)

    def fake_candles(netuid, days=7):
        started.wait(timeout=5)
        return [{"close": float(netuid), "source_netuid": str(netuid)}]

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", fake_candles)
    forbidden = _forbid_network_fallback(monkeypatch)

    errors = []

    def run(netuid):
        try:
            pf.fetch_ohlcv(netuid, cache_path=str(cache_path), pairs_path=pairs_path, use_cache=True)
        except Exception as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(netuid,)) for netuid in ("1", "2")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    saved = json.loads(cache_path.read_text())
    assert set(saved) >= {"1", "2"}
    assert saved["1"]["candles"][0]["close"] == 1.0
    assert saved["2"]["candles"][0]["close"] == 2.0
    assert forbidden == []


def test_unavailable_cache_expires_after_30_seconds(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    now = time.time()
    cache_path.write_text(
        json.dumps(
            {
                "1": {
                    "source": "unavailable",
                    "cached_at": now - 31,
                    "candles": [],
                }
            }
        )
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    calls = {"n": 0}

    def fake_candles(netuid, days=7):
        calls["n"] += 1
        return [{"close": 9.0}]

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", fake_candles)
    forbidden = _forbid_network_fallback(monkeypatch)
    candles = pf.fetch_ohlcv(
        "1", cache_path=str(cache_path), pairs_path=_tmc_only_pairs(tmp_path, "1"), use_cache=True
    )
    assert calls["n"] == 1
    assert candles[0]["close"] == 9.0
    assert forbidden == []


def test_unavailable_cache_hits_inside_30_seconds(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "1": {
                    "source": "unavailable",
                    "cached_at": time.time() - 10,
                    "candles": [],
                }
            }
        )
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    calls = {"n": 0}

    def fake_candles(netuid, days=7):
        calls["n"] += 1
        return [{"close": 9.0}]

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", fake_candles)
    forbidden = _forbid_network_fallback(monkeypatch)
    candles = pf.fetch_ohlcv(
        "1", cache_path=str(cache_path), pairs_path=_tmc_only_pairs(tmp_path, "1"), use_cache=True
    )
    assert calls["n"] == 0
    assert candles == []
    assert forbidden == []


def test_concurrent_fetch_keep_both_keys(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    cache_path.write_text(
        json.dumps(
            {
                "1": {"source": "taomarketcap", "cached_at": time.time(), "candles": [{"close": 1.0}]},
                "9": {"source": "taomarketcap", "cached_at": 0.0, "candles": [{"close": 9.0}]},
            }
        )
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    pairs_path = _tmc_only_pairs(tmp_path, "2")
    started = threading.Barrier(2)

    def fake_candles(netuid, days=7):
        started.wait(timeout=5)
        return [{"close": 2.0}]

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", fake_candles)
    forbidden = _forbid_network_fallback(monkeypatch)

    errors = []

    def fetch_one(netuid):
        try:
            started.wait(timeout=5)
            pf.fetch_ohlcv(
                netuid,
                cache_path=str(cache_path),
                pairs_path=pairs_path,
                use_cache=True,
            )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=fetch_one, args=("2",)), threading.Thread(target=fetch_one, args=("9",))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    saved = json.loads(cache_path.read_text())
    assert "2" in saved and "9" in saved
    assert saved["1"]["candles"][0]["close"] == 1.0
    assert forbidden == []


def test_lock_timeout_returns_fetched_candles(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda netuid, days=7: [{"close": 4.0}])
    forbidden = _forbid_network_fallback(monkeypatch)

    def boom(*_a, **_k):
        raise TimeoutError("locked")

    monkeypatch.setattr(pf, "update_price_cache", boom)
    candles = pf.fetch_ohlcv(
        "3", cache_path=str(cache_path), pairs_path=_tmc_only_pairs(tmp_path, "3"), use_cache=True
    )
    assert candles[0]["close"] == 4.0
    assert not cache_path.exists()
    assert forbidden == []


def test_normalize_waits_for_price_cache_lock(tmp_path):
    """A startup rename must not replace a file a sibling writer is updating."""
    cache_path = tmp_path / "price_cache.json"
    cache_path.write_text(json.dumps({"01": {"candles": [1]}}))
    started = threading.Event()
    release = threading.Event()

    def hold():
        from internal.file_utils import file_lock, safe_write_json

        with file_lock(str(cache_path)):
            started.set()
            assert release.wait(timeout=5)
            latest = pf._load_json(str(cache_path))
            latest["2"] = {"candles": [2]}
            safe_write_json(str(cache_path), latest, indent=None, separators=(",", ":"))

    holder = threading.Thread(target=hold)
    holder.start()
    assert started.wait(timeout=5)

    from internal.council.price_reference import normalize_price_cache_keys

    outcome = {}

    def rename():
        outcome["renamed"] = normalize_price_cache_keys(str(cache_path))

    renamer = threading.Thread(target=rename)
    renamer.start()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline and not renamer.is_alive() and "renamed" not in outcome:
        time.sleep(0.01)
    assert "renamed" not in outcome
    assert renamer.is_alive()
    release.set()
    renamer.join(timeout=5)
    holder.join(timeout=5)

    assert outcome["renamed"] == 1
    saved = json.loads(cache_path.read_text())
    assert "1" in saved
    assert "2" in saved
    assert "01" not in saved


def test_price_cache_refresher_rejects_overlapping_cycles(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "1")
    _write_cache(cache_path, {"1": {"source": "taomarketcap_derived", "cached_at": time.time() - 9999, "fetched_at": pf._now_iso(), "candles": _hourly_candles(35)}})
    gate, in_read = threading.Event(), threading.Event()
    real_read = soul_map_io.read_blob_checked
    def slow_read(path):
        in_read.set()
        assert gate.wait(timeout=5)
        return real_read(path)

    monkeypatch.setattr(soul_map_io, "read_blob_checked", slow_read)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: _hourly_candles(35))
    _forbid_network_fallback(monkeypatch)
    results: list[dict] = []
    run = lambda: results.append(pcr.run_refresh_cycle(cache_path=str(cache_path), pairs_path=pairs, netuids=["1"], batch_size=1))
    t1 = threading.Thread(target=run)
    t1.start()
    assert in_read.wait(timeout=5)
    run()
    gate.set()
    t1.join(timeout=10)
    assert [bool(r.get("skipped")) for r in results] == [True, False] and results[1]["ok"]


def test_refresher_continues_after_lock_timeout(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "20", "21")
    lock_calls: list[int] = []
    real_update = pf.update_price_cache
    def flaky_update(path, mutate, **kw):
        lock_calls.append(1)
        if len(lock_calls) == 1:
            raise TimeoutError("busy")
        return real_update(path, mutate, **kw)

    monkeypatch.setattr(pf, "update_price_cache", flaky_update)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: _hourly_candles(35))
    _forbid_network_fallback(monkeypatch)
    stats = pcr.run_refresh_cycle(cache_path=str(cache_path), pairs_path=pairs, netuids=["20", "21"], batch_size=1)
    assert stats["updated"] >= 1 and len(lock_calls) == 2
    assert "21" in json.loads(cache_path.read_text(encoding="utf-8"))


def test_gecko_429_cooldown_persists_when_tmc_fallback_succeeds(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, "20")
    _write_cache(cache, {})
    gecko_calls, tmc_calls = [], []
    def gecko_429(*_a, **_k):
        gecko_calls.append("gecko")
        return _raise_429("3600")(*_a, **_k)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko_429)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: (tmc_calls.append("tmc") or _hourly_candles(35)))
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    before = time.time()
    pf.fetch_ohlcv("20", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    row = _read_row(cache, "20")
    assert gecko_calls == ["gecko"] and tmc_calls == ["tmc"] and row["source"] == "taomarketcap_derived"
    assert row["source_retry_after"]["geckoterminal"] >= before + 3590
    gecko_calls.clear()
    tmc_calls.clear()
    row["cached_at"] = time.time() - 9999
    _write_cache(cache, {"20": row})
    pf.fetch_ohlcv("20", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert gecko_calls == [] and tmc_calls == ["tmc"]


def test_concurrent_stale_fallback_merges_gecko_cooldown(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _gecko_tmc_pairs(tmp_path, "22")
    _write_cache(cache, {})
    cache_path = os.path.abspath(str(cache))
    thread_clock = {"slow": 1_000.0, "fast": 1_010.0}
    fast_written = threading.Event()
    fast_entered_gecko = threading.Event()
    initial_cache_read = threading.Barrier(2)
    cache_read_pass = {"slow": 0, "fast": 0}
    real_update, real_read_blob, real_time = pf.update_price_cache, soul_map_io.read_blob_checked, time.time

    def synced_read_blob(path: str):
        checked = real_read_blob(path)
        if os.path.abspath(path) == cache_path and (n := threading.current_thread().name) in cache_read_pass:
            cache_read_pass[n] += 1
            if cache_read_pass[n] == 1:
                initial_cache_read.wait(timeout=5)
        return checked

    monkeypatch.setattr(time, "time", lambda: thread_clock.get(threading.current_thread().name, real_time()))
    monkeypatch.setattr(soul_map_io, "read_blob_checked", synced_read_blob)
    def update_after_fast(path, mutate, **kw):
        real_update(path, mutate, **kw)
        if threading.current_thread().name == "fast":
            fast_written.set()

    def gecko_stub(*_a, **_k):
        if threading.current_thread().name == "fast":
            fast_entered_gecko.set()
        if threading.current_thread().name == "slow":
            assert fast_entered_gecko.wait(timeout=5)
            return _raise_429("3600")(*_a, **_k)
        return _hourly_candles(35)

    def tmc_stub(*_a, **_k):
        if threading.current_thread().name == "slow":
            assert fast_written.wait(timeout=5)
            return _hourly_candles(35)
        raise AssertionError("fast path should not call TMC")

    monkeypatch.setattr(pf, "update_price_cache", update_after_fast)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", gecko_stub)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", tmc_stub)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])
    errors: list[BaseException] = []
    def run(_name: str):
        try:
            pf.fetch_ohlcv("22", cache_path=str(cache), pairs_path=pairs, use_cache=True)
        except BaseException as exc:
            errors.append(exc)
    threads = [threading.Thread(target=run, args=(n,), name=n) for n in ("slow", "fast")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    row = _read_row(cache, "22")
    assert errors == [] and row["source"] == "geckoterminal" and row["cached_at"] == thread_clock["fast"]
    assert (row.get("source_retry_after") or {}).get("geckoterminal") == thread_clock["slow"] + 3600.0


def test_price_cache_refresher_batches_netuids_in_one_locked_write(tmp_path, monkeypatch):
    cache_path = tmp_path / "price_cache.json"
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(json.dumps({str(n): {"taomarketcap_netuid": str(n)} for n in (1, 2, 3)}))
    lock_calls: list[int] = []
    real_update = pf.update_price_cache
    monkeypatch.setattr(pf, "update_price_cache", lambda path, mutate, **kw: (lock_calls.append(1), real_update(path, mutate, **kw))[1])

    def fake_entry(netuid, **_k):
        now = time.time()
        entry = {"source": "taomarketcap_derived", "cached_at": now, "fetched_at": pf._now_iso(), "candles": _hourly_candles(35)}
        return pf.OhlcvFetchOutcome(candles=entry["candles"], cache_key=str(netuid), entry=entry, source="taomarketcap_derived", response_at=now)

    monkeypatch.setattr(pcr, "_refresh_netuid_entry", fake_entry)
    stats = pcr.run_refresh_cycle(cache_path=str(cache_path), pairs_path=str(pairs_path), netuids=["1", "2", "3"], batch_size=3)
    assert stats["updated"] >= 3 and len(lock_calls) == 1
