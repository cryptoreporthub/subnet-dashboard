"""Tests for dynamic subnet_universe discovery and INFO logging in price_cache_refresher."""

from __future__ import annotations

import json
import logging
import time
from typing import List

import pytest

import internal.app_logging as app_logging
import internal.indicators.price_cache_refresher as pcr
import internal.indicators.price_fetcher as pf
import internal.subnet_universe as su
from tests.test_price_fetcher_concurrency import (
    _forbid_network_fallback,
    _hourly_candles,
    _raise_429,
    _read_row,
    _tmc_only_pairs,
    _write_cache,
)


@pytest.fixture(autouse=True)
def _clean_refresher_state(monkeypatch):
    pf.reset_source_cooldowns()
    monkeypatch.setattr(pcr, "PRICE_CACHE_GECO_PACE_SECONDS", 0.0)
    yield
    pf.reset_source_cooldowns()


def _stub_tmc_fetch(monkeypatch, calls: List[str]):
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda nid, days=7: (calls.append(str(nid)) or _hourly_candles(35)),
    )
    _forbid_network_fallback(monkeypatch)


def test_live_subnet_missing_from_pairs_is_refreshed(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "1", "2")
    monkeypatch.setattr(su, "get_netuids", lambda: [0, 1, 2, 130, 145])
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)

    stats = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
    )

    assert stats["ok"] is True
    assert stats["updated"] == 4
    assert sorted(calls, key=int) == ["1", "2", "130", "145"]
    for nid in ("1", "2", "130", "145"):
        assert len(_read_row(cache, nid)["candles"]) == 35


@pytest.mark.parametrize(
    "universe_fn",
    [
        lambda: (_ for _ in ()).throw(RuntimeError("universe down")),
        lambda: [],
    ],
    ids=["raises", "empty"],
)
def test_failing_or_empty_universe_falls_back_to_pair_keys_with_warning(
    tmp_path, monkeypatch, caplog, universe_fn
):
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "1", "2")
    monkeypatch.setattr(su, "get_netuids", universe_fn)
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)

    with caplog.at_level(logging.WARNING, logger="internal.indicators.price_cache_refresher"):
        stats = pcr.run_refresh_cycle(
            cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
        )

    assert stats["ok"] is True
    assert sorted(calls, key=int) == ["1", "2"]
    assert any(
        rec.levelno >= logging.WARNING and "universe" in rec.getMessage().lower()
        for rec in caplog.records
    )


def test_new_netuid_appearing_between_cycles_is_refreshed_without_restart(
    tmp_path, monkeypatch
):
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "1")
    current_netuids: List[int] = [1, 130]
    monkeypatch.setattr(su, "get_netuids", lambda: list(current_netuids))
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)

    first = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
    )
    assert first["ok"] is True
    assert sorted(calls, key=int) == ["1", "130"]

    current_netuids.append(146)
    calls.clear()
    second = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
    )
    assert second["ok"] is True
    assert calls == ["146"]
    assert len(_read_row(cache, "146")["candles"]) == 35


def test_union_deduplicates_and_skips_root(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "1", "2")
    monkeypatch.setattr(su, "get_netuids", lambda: [0, 2, 140])
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)

    stats = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
    )

    assert stats["ok"] is True
    assert sorted(calls, key=int) == ["1", "2", "140"]
    assert len(calls) == 3


def test_refresher_logger_is_in_info_loggers_and_configured():
    name = "internal.indicators.price_cache_refresher"
    assert name in app_logging.INFO_LOGGERS
    logging.getLogger(name).setLevel(logging.NOTSET)
    app_logging.configure_app_logging()
    assert logging.getLogger(name).level == logging.INFO


@pytest.mark.parametrize(
    "cache_content",
    [None, "{corrupt-json", "", "{}"],
    ids=["missing_cache", "corrupt_cache", "empty_file_cache", "empty_dict_cache"],
)
def test_cold_boot_price_cache_states_with_universe(tmp_path, monkeypatch, cache_content):
    cache = tmp_path / "price_cache.json"
    if cache_content is not None:
        cache.write_text(cache_content, encoding="utf-8")
    pairs = _tmc_only_pairs(tmp_path, "7")
    monkeypatch.setattr(su, "get_netuids", lambda: [130])
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)

    stats = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
    )

    assert stats["ok"] is True
    assert sorted(calls, key=int) == ["7", "130"]
    assert len(_read_row(cache, "7")["candles"]) == 35
    assert len(_read_row(cache, "130")["candles"]) == 35


@pytest.mark.parametrize(
    "universe_content",
    [None, "{corrupt-json"],
    ids=["missing_universe_file", "corrupt_universe_file"],
)
def test_cold_boot_universe_snapshot_states_fall_back_to_pairs(
    tmp_path, monkeypatch, caplog, universe_content
):
    ufile = tmp_path / "subnet_universe.json"
    if universe_content is not None:
        ufile.write_text(universe_content, encoding="utf-8")
    provider = su.SubnetUniverseProvider(persist_file=str(ufile))
    monkeypatch.setattr(su, "get_provider", lambda: provider)

    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "7")
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)

    with caplog.at_level(logging.WARNING, logger="internal.indicators.price_cache_refresher"):
        stats = pcr.run_refresh_cycle(
            cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
        )

    assert stats["ok"] is True
    assert calls == ["7"]
    assert any("universe" in rec.getMessage().lower() for rec in caplog.records)


def test_live_prices_disabled_skips_universe_and_network(tmp_path, monkeypatch):
    cache = tmp_path / "price_cache.json"
    _write_cache(cache, {})
    pairs = _tmc_only_pairs(tmp_path, "1")
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", False)
    monkeypatch.setattr(
        su,
        "get_netuids",
        lambda: (_ for _ in ()).throw(AssertionError("get_netuids must not run when live prices off")),
    )

    stats = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=pairs, netuids=None, batch_size=10
    )

    assert stats["ok"] is True
    assert stats["updated"] == 0
    assert stats.get("disabled") is True


def test_cycle_stats_and_tick_log_distinguish_working_rate_limited_and_failing(
    tmp_path, monkeypatch, caplog
):
    cache = tmp_path / "price_cache.json"
    now = time.time()
    _write_cache(
        cache,
        {
            "1": {
                "source": "taomarketcap_derived",
                "cached_at": now,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            },
            "3": {
                "source": "geckoterminal",
                "unit": "tao",
                "cached_at": now - 9999,
                "fetched_at": pf._now_iso(),
                "candles": _hourly_candles(35),
            },
        },
    )
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps(
            {
                "1": {"taomarketcap_netuid": "1"},
                "2": {
                    "geckoterminal": {
                        "network": "bittensor",
                        "pool": "0-2",
                        "base_is_alpha": True,
                        "price_token": "base",
                    }
                },
                "3": {
                    "geckoterminal": {
                        "network": "bittensor",
                        "pool": "0-3",
                        "base_is_alpha": True,
                        "price_token": "base",
                    }
                },
                "4": {"taomarketcap_netuid": "4"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(su, "get_netuids", lambda: [])
    monkeypatch.setattr(pf, "USE_LIVE_PRICES", True)
    monkeypatch.setattr(pf, "_fetch_geckoterminal_ohlcv", _raise_429("120"))
    monkeypatch.setattr(
        pf,
        "_fetch_tmc_subnet_candles",
        lambda nid, days=7: (_ for _ in ()).throw(RuntimeError("tmc error")),
    )
    monkeypatch.setattr(
        pf,
        "_fetch_rpc_subnet_candles",
        lambda nid, days=7: (_ for _ in ()).throw(RuntimeError("rpc error")),
    )

    stats = pcr.run_refresh_cycle(
        cache_path=str(cache), pairs_path=str(pairs_path), netuids=None, batch_size=10
    )

    assert stats["total"] == 4
    assert stats["updated"] == 0
    assert stats["fresh"] == 1
    assert stats["rate_limited"] == 2
    assert stats["failed"] == 1

    scheduled = {}

    def _capture_schedule(job_id, fn, interval, start_delay_seconds=0):
        scheduled["fn"] = fn

    monkeypatch.setattr(pcr, "_started", False)
    monkeypatch.setattr("internal.job_scheduler.schedule_interval_seconds", _capture_schedule)
    monkeypatch.setattr(pcr, "run_refresh_cycle", lambda: stats)
    pcr.start_price_cache_refresher(immediate=True)
    with caplog.at_level(logging.INFO, logger="internal.indicators.price_cache_refresher"):
        scheduled["fn"]()

    msgs = [
        r.getMessage()
        for r in caplog.records
        if r.name == "internal.indicators.price_cache_refresher"
    ]
    assert any(
        "total=4 updated=0 fresh=1 skipped_retry=0 rate_limited=2 failed=1" in m
        for m in msgs
    ), f"expected structured summary log, got {msgs!r}"


def test_batch_write_error_counts_fetched_rows_as_failed(tmp_path, monkeypatch):
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)
    monkeypatch.setattr(
        pf, "update_price_cache", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full"))
    )
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(json.dumps({"1": {"taomarketcap_netuid": "1"}}), encoding="utf-8")

    stats = pcr.run_refresh_cycle(
        cache_path=str(tmp_path / "price_cache.json"), pairs_path=str(pairs_path), netuids=["1"]
    )

    assert calls == ["1"]
    assert (stats["total"], stats["updated"], stats["failed"]) == (1, 0, 1)


def test_one_netuid_raising_counts_as_failed_and_cycle_continues(tmp_path, monkeypatch):
    calls: List[str] = []
    _stub_tmc_fetch(monkeypatch, calls)
    refresh = pcr._refresh_netuid_entry

    def _refresh(netuid, **kwargs):
        if netuid == "1":
            raise RuntimeError("boom")
        return refresh(netuid, **kwargs)

    monkeypatch.setattr(pcr, "_refresh_netuid_entry", _refresh)
    pairs_path = tmp_path / "price_pairs.json"
    pairs_path.write_text(
        json.dumps({n: {"taomarketcap_netuid": n} for n in ("1", "2")}), encoding="utf-8"
    )

    stats = pcr.run_refresh_cycle(
        cache_path=str(tmp_path / "price_cache.json"),
        pairs_path=str(pairs_path),
        netuids=["1", "2"],
    )

    assert calls == ["2"]
    assert (stats["total"], stats["updated"], stats["failed"]) == (2, 1, 1)
