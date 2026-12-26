"""Issue #1732 Unit 0 storage hotfixes (red-first integration tests)."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import threading
import time
from pathlib import Path

import internal.freshness as freshness
import internal.indicators.price_fetcher as pf
from internal.council import daily_pick_engine as dpe
from internal.council import pick_scheduler
from internal.council import state_vector as sv
from internal.council.price_reference import _bust_cache_ttl, normalize_price_cache_keys
from internal.indicators.routes import api_indicators_convergence
from internal.judges.subnet_judges import score_subnet


def _tmc_pairs(tmp_path, netuid: str) -> str:
    path = tmp_path / "price_pairs.json"
    path.write_text(json.dumps({netuid: {"taomarketcap_netuid": netuid}}))
    return str(path)


def _stub_tmc(monkeypatch, close: float = 3.14):
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", lambda *_a, **_k: [{"close": close}])
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError()))


def test_fetch_ohlcv_quarantines_corrupt_cache_and_rewrites(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    cache.write_bytes(b"not-json{{")
    pairs = _tmc_pairs(tmp_path, "5")
    _stub_tmc(monkeypatch)

    candles = pf.fetch_ohlcv("5", cache_path=str(cache), pairs_path=pairs, use_cache=True)
    assert candles and candles[0]["close"] == 3.14
    corrupt = tmp_path / "price_cache.json.corrupt"
    assert corrupt.exists()
    assert corrupt.read_bytes() == b"not-json{{"
    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert "5" in saved
    assert "\n" not in cache.read_text(encoding="utf-8")
    _bust_cache_ttl("5", str(cache))


def test_update_price_cache_noop_mutate_after_quarantine_leaves_empty_file(tmp_path):
    cache = tmp_path / "price_cache.json"
    cache.write_bytes(b"not-json{{")
    pf.update_price_cache(str(cache), lambda _d: False)
    assert cache.is_file()
    assert json.loads(cache.read_text(encoding="utf-8")) == {}
    assert (tmp_path / "price_cache.json.corrupt").exists()


def test_fetch_ohlcv_survives_bad_lock_and_replace_errors(tmp_path, monkeypatch):
    real_update = pf.update_price_cache
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_pairs(tmp_path, "8")
    _stub_tmc(monkeypatch)

    dir_cache = tmp_path / "cache_dir"
    dir_cache.mkdir()
    monkeypatch.setattr(pf, "update_price_cache", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
    t0 = time.monotonic()
    candles = pf.fetch_ohlcv("8", cache_path=str(dir_cache), pairs_path=pairs, use_cache=True)
    assert time.monotonic() - t0 < 1.0
    assert candles[0]["close"] == 3.14

    def bad_flock(_fd, _op):
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr("fcntl.flock", bad_flock)
    monkeypatch.setattr(pf, "update_price_cache", real_update)
    t0 = time.monotonic()
    candles = pf.fetch_ohlcv("8", cache_path=str(tmp_path / "pc2.json"), pairs_path=pairs, use_cache=True)
    assert time.monotonic() - t0 < 1.0
    assert candles

    orig_replace = os.replace

    def boom_replace(src, dst):
        if str(dst).endswith(".corrupt"):
            raise OSError(errno.EXDEV, "replace failed")
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", boom_replace)
    corrupt_me = tmp_path / "pc3.json"
    corrupt_me.write_text("not-json")
    candles = pf.fetch_ohlcv("8", cache_path=str(corrupt_me), pairs_path=pairs, use_cache=True)
    assert candles
    assert normalize_price_cache_keys(str(corrupt_me)) == 0


def test_concurrent_cache_writes_preserve_both_keys(tmp_path, monkeypatch):
    from internal.file_utils import safe_write_json as real_safe_write_json

    cache_path = tmp_path / "price_cache.json"
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    pairs_path = _tmc_pairs(tmp_path, "1")
    started = threading.Barrier(2)

    def slow_safe(path, data, **kwargs):
        time.sleep(0.05)
        return real_safe_write_json(path, data, **kwargs)

    monkeypatch.setattr("internal.file_utils.safe_write_json", slow_safe)

    def fake_candles(netuid, days=7):
        started.wait(timeout=5)
        return [{"close": float(netuid)}]

    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", fake_candles)
    errors = []

    def work(netuid):
        try:
            pf.fetch_ohlcv(netuid, cache_path=str(cache_path), pairs_path=pairs_path, use_cache=True)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(n,)) for n in ("1", "2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    body = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "1" in body and "2" in body


def test_price_cache_memo_tracks_path_not_stale_bytes(tmp_path, monkeypatch):
    cache_a = tmp_path / "a" / "price_cache.json"
    cache_b = tmp_path / "b" / "price_cache.json"
    cache_a.parent.mkdir(parents=True)
    cache_b.parent.mkdir(parents=True)
    good = {"7": {"source": "taomarketcap", "candles": [{"close": 1.0}] * 32, "cached_at": 0}}
    cache_a.write_text(json.dumps(good))
    monkeypatch.setattr(sv, "_PRICE_CACHE_PATH", str(cache_a))
    sv._price_cache_memo = None
    assert sv._load_price_cache()["7"]["candles"]

    cache_a.write_text("{broken")
    assert sv._load_price_cache()["7"]["candles"]

    cache_a.write_text(json.dumps(good))
    os.utime(cache_a, (cache_a.stat().st_mtime, cache_a.stat().st_mtime))
    cache_a.write_text(json.dumps(good))
    assert sv._load_price_cache()["7"]["candles"]

    cache_b.write_text("{broken")
    monkeypatch.setattr(sv, "_PRICE_CACHE_PATH", str(cache_b))
    got = sv._load_price_cache()
    assert "7" not in got

    if cache_a.exists():
        cache_a.unlink()
    sv._price_cache_memo = None
    monkeypatch.setattr(sv, "_PRICE_CACHE_PATH", str(cache_a))
    assert sv._load_price_cache() == {}


def test_price_data_freshness_marks_embedded_stale_and_bad_roots(tmp_path):
    cache = tmp_path / "price_cache.json"
    stale_iso = "2020-01-01T00:00:00+00:00"
    cache.write_text(
        json.dumps(
            {
                "1": {"fetched_at": stale_iso, "cached_at": 0, "source": "taomarketcap", "candles": []},
                "bad": 3.14,
            }
        )
    )
    fresh_mtime = time.time()
    os.utime(cache, (fresh_mtime, fresh_mtime))
    meta = freshness.price_data_freshness(str(cache))
    assert meta["source"] == "embedded"
    assert meta["is_stale"] is True

    cache.write_bytes(b"{")
    assert freshness.price_data_freshness(str(cache))["is_stale"] is True
    dir_path = tmp_path / "cache_dir"
    dir_path.mkdir()
    assert freshness.price_data_freshness(str(dir_path))["is_stale"] is True
    list_root = tmp_path / "list.json"
    list_root.write_text("[]")
    assert freshness.price_data_freshness(str(list_root))["is_stale"] is True


def test_indicators_convergence_route_timeout_and_orphan_worker(monkeypatch):
    import server
    from fastapi.responses import JSONResponse

    worker_busy = threading.Event()
    release = threading.Event()
    calls = {"n": 0}
    timeout_s = 0.15

    monkeypatch.setattr("server._get_subnets_hydrate", lambda: ([], None))

    def slow_build(_subnets):
        calls["n"] += 1
        worker_busy.set()
        release.wait(timeout=5)
        return {
            "subnets": [],
            "data_available": False,
            "source": "none",
            "reason": "stub",
        }

    monkeypatch.setattr(
        "internal.indicators.routes.build_indicators_convergence",
        slow_build,
    )
    monkeypatch.setattr(server, "PICK_HANDLER_TIMEOUT", timeout_s)

    async def runner():
        orphan = asyncio.create_task(api_indicators_convergence())
        for _ in range(100):
            if worker_busy.is_set():
                break
            await asyncio.sleep(0.01)
        assert worker_busy.is_set(), "orphan build never occupied the worker"
        behind = await api_indicators_convergence()
        assert isinstance(behind, JSONResponse)
        payload = json.loads(behind.body.decode())
        assert payload.get("error") == "indicators_convergence_unavailable"
        t0 = time.monotonic()
        again = await api_indicators_convergence()
        elapsed = time.monotonic() - t0
        assert elapsed >= timeout_s * 0.4
        assert isinstance(again, JSONResponse)
        release.set()
        try:
            await asyncio.wait_for(orphan, timeout=2.0)
        finally:
            release.set()

    asyncio.run(runner())
    assert calls["n"] >= 1


def test_blockmachine_price_delta_does_not_change_pulse_score(monkeypatch):
    subnet = {
        "netuid": 12,
        "name": "Memo",
        "price": 1.0,
        "price_change_24h": 4.0,
        "volume": 5000,
    }
    base = score_subnet(12, dict(subnet))
    subnet["blockmachine_price_delta"] = 0.5
    bumped = score_subnet(12, subnet)
    assert bumped["pulse"]["score"] == base["pulse"]["score"]


def test_scheduler_hold_respects_real_model_and_epoch_hold_rows(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    today = dpe._today_str()
    stamp = f"{today}T20:00:00.000000Z"
    monkeypatch.setattr(dpe, "_now_stamp", lambda: stamp)

    def _row(action, **extra):
        row = {
            "status": "ok",
            "date": today,
            "timestamp_utc": stamp,
            "build_started_at": stamp,
            "action": action,
            "pick": None,
            "scheduler_hold": action == "HOLD" and extra.get("scheduler_hold"),
        }
        row.update(extra)
        return row

    model_hold = _row("HOLD", reason="low confidence", hold_kind="model")
    epoch_hold = _row(
        "HOLD",
        reason="custom epoch downgrade",
        epoch_reset_note=True,
    )
    data_hold = _row("HOLD", reason="feed", hold_kind="data")
    path.write_text(json.dumps([model_hold]), encoding="utf-8")
    monkeypatch.setattr(dpe, "DAILY_PICKS_PATH", str(path))
    monkeypatch.setattr(
        "internal.council_ledger.paths.council_ledger_enabled", lambda: False
    )

    out = dpe.write_scheduler_hold("tick failed")
    assert out.get("hold_kind") == "model"

    path.write_text(json.dumps([epoch_hold]), encoding="utf-8")
    out = dpe.write_scheduler_hold("tick failed")
    assert out.get("epoch_reset_note") is True
    assert out["reason"] == "custom epoch downgrade"

    path.write_text(json.dumps([data_hold]), encoding="utf-8")
    out = dpe.write_scheduler_hold("tick failed")
    assert out.get("scheduler_hold") is True
    assert out.get("reason") == "tick failed"


def test_scheduler_state_writes_under_lock_without_tmp_leaks(tmp_path, monkeypatch, caplog):
    from internal.file_utils import file_lock

    path = tmp_path / "pick_scheduler_state.json"
    monkeypatch.setattr(pick_scheduler, "PICK_SCHEDULER_STATE_PATH", str(path))
    version = {"v": 0}
    monkeypatch.setattr(pick_scheduler, "get_pick_scheduler_state", lambda: dict(version))
    caplog.set_level(logging.WARNING, logger="internal.council.pick_scheduler")

    holder_ready = threading.Event()
    release_holder = threading.Event()

    def holder():
        with file_lock(str(path)):
            holder_ready.set()
            release_holder.wait(timeout=3)

    holder_thread = threading.Thread(target=holder)
    writer_thread = threading.Thread(
        target=lambda: pick_scheduler._write_scheduler_state({"tick": 1})
    )
    holder_thread.start()
    assert holder_ready.wait(timeout=2)
    writer_thread.start()
    version["v"] = 99
    time.sleep(0.05)
    release_holder.set()
    holder_thread.join(timeout=3)
    writer_thread.join(timeout=3)

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored.get("tick") == 1
    assert stored.get("v") == 99
    assert not list(path.parent.glob(f"{path.name}*.tmp"))

    for _ in range(30):
        threads = [
            threading.Thread(target=pick_scheduler._write_scheduler_state, args=({"n": i},))
            for i in range(8)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5)
    json.loads(path.read_text(encoding="utf-8"))
    assert "pick scheduler state write failed" not in caplog.text.lower()