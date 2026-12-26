"""Hydration memo + OhlcvFetchOutcome.dispatched (issue #1765 PR1 TOCTOU)."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import internal.indicators.price_fetcher as pf
from internal.council import price_reference as pr
from internal.indicators import price_cache_refresher as pcr
from tests.test_price_fetcher_concurrency import _hourly_candles, _tmc_only_pairs, _write_cache


def _inject_all_source_cooldown(cache_path: str, netuid: str) -> None:
    future = time.time() + 3600

    def _merge(data: dict) -> bool:
        row = data.setdefault(str(netuid), {})
        row["source_retry_after"] = {
            "taomarketcap": future,
            "blockmachine": future,
        }
        row.setdefault("candles", _hourly_candles(10))
        row.setdefault("source", "taomarketcap_derived")
        row.setdefault("cached_at", time.time() - 9999)
        return True

    pf.update_price_cache(cache_path, _merge)


def _seed_stale_row(cache, netuid: str) -> None:
    _write_cache(
        cache,
        {
            netuid: {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )


def _hydrate(path: str, netuid: str, cache) -> bool:
    if path == "live":
        return pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache))
    resolve_at = datetime.now(timezone.utc) - timedelta(hours=30)
    return pr.hydrate_candles_for_netuid_historical(netuid, resolve_at, cache_path=str(cache))


@pytest.mark.parametrize(
    "path,memo_attr,netuid",
    [
        ("live", "_hydrate_memo", "11"),
        ("hist", "_hydrate_hist_memo", "12"),
    ],
)
def test_hydrate_false_when_cooldown_written_before_fetch_work(
    tmp_path, monkeypatch, path, memo_attr, netuid
):
    """Cooldown appearing after memo lock-in must not leave memo or return True."""
    getattr(pr, memo_attr).clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _seed_stale_row(cache, netuid)
    real_work = pf._fetch_ohlcv_work

    def work_with_injected_cooldown(*args, **kwargs):
        _inject_all_source_cooldown(str(cache), netuid)
        return real_work(*args, **kwargs)

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_ohlcv_work", work_with_injected_cooldown)

    assert _hydrate(path, netuid, cache) is False
    assert getattr(pr, memo_attr).get(netuid) is None


@pytest.mark.parametrize(
    "path,memo_attr,netuid",
    [
        ("live", "_hydrate_memo", "13"),
        ("hist", "_hydrate_hist_memo", "14"),
    ],
)
def test_concurrent_hydration_single_in_flight_fetch(
    tmp_path, monkeypatch, path, memo_attr, netuid
):
    """While one hydration holds the in-flight memo, a second caller must not fetch."""
    getattr(pr, memo_attr).clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _seed_stale_row(cache, netuid)
    entered = threading.Event()
    release = threading.Event()
    fetch_calls: list[str] = []

    def blocking_outcome(subnet_id, **_kwargs):
        fetch_calls.append(str(subnet_id))
        entered.set()
        assert release.wait(timeout=3.0)
        return pf.OhlcvFetchOutcome(
            candles=[],
            cache_key=str(subnet_id),
            source="unavailable",
            dispatched=True,
        )

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_ohlcv_and_maybe_write", blocking_outcome)

    worker = threading.Thread(target=_hydrate, args=(path, netuid, cache))
    worker.start()
    assert entered.wait(timeout=3.0)
    assert _hydrate(path, netuid, cache) is False
    assert len(fetch_calls) == 1
    release.set()
    worker.join(timeout=3.0)


def test_dispatched_failed_fetch_stays_throttled(tmp_path, monkeypatch):
    """A dispatched provider attempt that yields no candles must still throttle."""
    pr._hydrate_memo.clear()
    netuid = "15"
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _seed_stale_row(cache, netuid)
    fetch_calls: list[str] = []

    def empty_tmc(*_a, **_k):
        fetch_calls.append("tmc")
        return []

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_tmc_subnet_candles", empty_tmc)
    monkeypatch.setattr(pf, "_fetch_rpc_subnet_candles", lambda *_a, **_k: [])

    first = pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache))
    assert first is True
    assert len(fetch_calls) == 1
    assert pr._hydrate_memo.get(netuid) is not None

    second = pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache))
    assert second is False
    assert len(fetch_calls) == 1


@pytest.mark.parametrize(
    "path,memo_attr,netuid",
    [
        ("live", "_hydrate_memo", "21"),
        ("hist", "_hydrate_hist_memo", "22"),
    ],
)
def test_hydrate_exception_keeps_memo_and_budget(
    tmp_path, monkeypatch, path, memo_attr, netuid
):
    """Raised hydrate must stay throttled and keep the resolver budget spent (main behavior)."""
    getattr(pr, memo_attr).clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _write_cache(
        cache,
        {
            netuid: {
                "source": "taomarketcap_derived",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(pf, "_fetch_ohlcv_and_maybe_write", _boom)

    with pr.resolver_hydration_budget(1):
        if path == "live":
            ok = pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache))
        else:
            resolve_at = datetime.now(timezone.utc) - timedelta(hours=30)
            ok = pr.hydrate_candles_for_netuid_historical(
                netuid, resolve_at, cache_path=str(cache)
            )
        assert ok is False
        assert getattr(pr, memo_attr).get(netuid) is not None
        assert pr._resolver_hydration_budget.get() == 0


def test_dispatched_unavailable_hydrate_preserves_cached_at(tmp_path, monkeypatch):
    """Dispatched failure must not zero cached_at (B1: no TTL bust)."""
    netuid = "27"
    pr._hydrate_memo.clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    cached_at = 1_700_000_000.0
    _write_cache(
        cache,
        {
            netuid: {
                "source": "taomarketcap_derived",
                "cached_at": cached_at,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )
    from tests.test_1765_pr1_price_cache import _stub_all_sources_fail

    _stub_all_sources_fail(monkeypatch)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    assert pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache)) is True
    row = json.loads(cache.read_text(encoding="utf-8"))[netuid]
    assert row["cached_at"] == cached_at
    assert len(row["candles"]) == 35


def test_undispatched_hydrate_restores_resolver_budget(tmp_path, monkeypatch):
    netuid = "28"
    pr._hydrate_memo.clear()
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _seed_stale_row(cache, netuid)
    future = time.time() + 3600

    def _merge(data: dict) -> bool:
        row = data.setdefault(netuid, {})
        row["source_retry_after"] = {"taomarketcap": future, "blockmachine": future}
        return True

    pf.update_price_cache(str(cache), _merge)
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    from tests.test_1765_pr1_price_cache import _deny_tmc_rpc

    _deny_tmc_rpc(monkeypatch)
    with pr.resolver_hydration_budget(1):
        assert pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache)) is False
        assert pr._resolver_hydration_budget.get() == 1


def test_undispatched_all_source_cooldown_preserves_last_error(tmp_path, monkeypatch):
    """Gemini F1a: do not rewrite unavailable row when no provider was dispatched."""
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "17")
    past_retry = time.time() - 10
    future_cd = time.time() + 3600
    _write_cache(
        cache,
        {
            "17": {
                "source": "unavailable",
                "cached_at": time.time() - 9999,
                "fetched_at": pf._now_iso(),
                "candles": [],
                "retry_after": past_retry,
                "last_error": "429 rate limited",
                "last_attempt_at": pf._now_iso(),
                "source_retry_after": {
                    "taomarketcap": future_cd,
                    "blockmachine": future_cd,
                },
            }
        },
    )
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    outcome = pf._fetch_ohlcv_and_maybe_write(
        "17",
        cache_path=str(cache),
        pairs_path=pairs,
        use_cache=True,
        allow_synthetic=False,
    )
    assert outcome.dispatched is False
    assert outcome.entry is None
    row = json.loads(cache.read_text(encoding="utf-8"))["17"]
    assert row["last_error"] == "429 rate limited"


def test_undispatched_hydrate_preserves_cached_at_and_candles(tmp_path, monkeypatch):
    """Undispatched hydrate must not corrupt TTL cache rows."""
    netuid = "23"
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    cached_at = time.time() - 10.0
    future = time.time() + 3600
    _write_cache(
        cache,
        {
            netuid: {
                "source": "taomarketcap_derived",
                "cached_at": cached_at,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
                "retry_after": 0.0,
                "source_retry_after": {
                    "taomarketcap": future,
                    "blockmachine": future,
                },
            }
        },
    )
    pr._hydrate_memo.clear()
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    from tests.test_1765_pr1_price_cache import _deny_tmc_rpc

    _deny_tmc_rpc(monkeypatch)
    assert len(pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs)) == 35
    assert pr.hydrate_candles_for_netuid(netuid, cache_path=str(cache)) is False
    row = json.loads(cache.read_text(encoding="utf-8"))[netuid]
    assert row["cached_at"] == cached_at
    assert len(pf.fetch_ohlcv(netuid, cache_path=str(cache), pairs_path=pairs)) == 35


def test_hydrate_ignore_ttl_dispatches_on_ttl_fresh_usable_row(tmp_path, monkeypatch):
    """Mutation M1: _run_hydrate must pass ignore_ttl=True so TTL-fresh rows still fetch."""
    pr._hydrate_memo.clear()
    cache = tmp_path / "price_cache.json"
    netuid = "51"
    pairs = _tmc_only_pairs(tmp_path, netuid)
    _write_cache(
        cache,
        {
            netuid: {
                "source": "taomarketcap_derived",
                "cached_at": time.time(),
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            }
        },
    )
    tmc_calls: list[str] = []
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "PRICE_PAIRS_PATH", pairs)
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda uid, **_k: (tmc_calls.append(str(uid)) or _hourly_candles(40)),
    )
    monkeypatch.setattr(
        pf,
        "_fetch_rpc_subnet_candles",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("rpc")),
    )
    assert pr.hydrate_candles_for_netuid(int(netuid), cache_path=str(cache)) is True
    assert tmc_calls == [netuid]


def test_fetch_live_off_empty_cache_writes_no_row(tmp_path, monkeypatch):
    """Gemini F1b: USE_LIVE_PRICES off must not create a bogus unavailable row."""
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", False)
    pf.fetch_ohlcv("18", cache_path=str(cache), use_cache=True)
    assert json.loads(cache.read_text(encoding="utf-8")) == {}


def test_refresher_no_writes_when_live_prices_off(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    pairs = _tmc_only_pairs(tmp_path, "16")
    _write_cache(cache, {})
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", False)

    def forbid_work(*_a, **_k):
        raise AssertionError("_fetch_ohlcv_work must not run when live prices off")

    monkeypatch.setattr(pf, "_fetch_ohlcv_work", forbid_work)
    stats = pcr.run_refresh_cycle(
        cache_path=str(cache),
        pairs_path=pairs,
        netuids=["16"],
        batch_size=1,
    )
    assert stats.get("updated") == 0
    assert json.loads(cache.read_text(encoding="utf-8")) == {}