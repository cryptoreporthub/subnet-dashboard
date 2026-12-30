"""Tests for the Whale Intelligence service."""

import json
import multiprocessing as mp
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from fetchers._sqlite import db_conn
from internal.whales.service import WhaleIntelligenceService, TRACKING_DIMENSIONS
from internal.whales.scanner import scan_subnet_delegations


def _mp_record_whale_events(config_path: str, data_path: str, prefix: str) -> None:
    svc = WhaleIntelligenceService(config_path=config_path, data_path=data_path)
    for i in range(10):
        svc.record_event(
            f"5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQ{i}",
            1,
            "buy",
            50.0,
            tx_hash=f"{prefix}-{i}",
        )


def _events(svc: WhaleIntelligenceService) -> list:
    return svc.events_since(datetime(2000, 1, 1, tzinfo=timezone.utc))


@contextmanager
def _commits(svc: WhaleIntelligenceService):
    seen: list = []
    with db_conn(svc.db_path) as conn:
        conn.set_trace_callback(lambda sql: seen.append(sql) if sql.startswith("COMMIT") else None)
    try:
        yield seen
    finally:
        with db_conn(svc.db_path) as conn:
            conn.set_trace_callback(None)


@pytest.fixture
def whale_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("WHALE_EVENT_RETENTION_DAYS", "0")
    config = tmp_path / "whales.json"
    data = tmp_path / "intel.json"
    config.write_text(
        json.dumps(
            {
                "flip_thresholds_hours": [6, 24, 72],
                "min_flip_count": 2,
                "min_tao_notional": 10.0,
                "rugger_risk_threshold": 0.5,
                "alpha_min_closed_trades": 2,
                "alpha_min_win_rate": 0.5,
                "market_mover_min_impact_score": 0.3,
                "conviction_min_hold_hours": 48,
                "rotator_min_subnets": 3,
            }
        )
    )
    return str(config), str(data)


def _seed_alpha_whale(svc: WhaleIntelligenceService, wallet: str, netuid: int = 12):
    """Two winning trades."""
    for day in (1, 2):
        svc.record_event(
            wallet, netuid, "buy", 500.0,
            timestamp=f"2026-07-0{day}T08:00:00+00:00",
            entry_price=1.0,
            market_cap_rank=30,
            total_stake_tao=200000,
        )
        svc.record_event(
            wallet, netuid, "sell", 500.0,
            timestamp=f"2026-07-0{day}T20:00:00+00:00",
            exit_price=1.2,
            price_change_after_hours=15.0,
        )


def _seed_rugger(svc: WhaleIntelligenceService, wallet: str, netuid: int = 18):
    for day in (1, 2):
        svc.record_event(wallet, netuid, "buy", 200.0, timestamp=f"2026-07-0{day}T08:00:00+00:00", entry_price=1.0)
        svc.record_event(wallet, netuid, "sell", 180.0, timestamp=f"2026-07-0{day}T14:00:00+00:00", exit_price=0.85)


def test_dimensions_defined():
    assert "ruggers" in TRACKING_DIMENSIONS
    assert "alpha_whales" in TRACKING_DIMENSIONS
    assert "market_movers" in TRACKING_DIMENSIONS
    assert len(TRACKING_DIMENSIONS) == 6


def test_alpha_whale_classification(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    wallet = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    _seed_alpha_whale(svc, wallet)

    profile = svc.get_profile(wallet)
    assert profile["win_rate"] == 1.0
    assert profile["avg_return_pct"] == 20.0
    assert "alpha_whales" in profile["classifications"]


def test_rugger_classification(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    wallet = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
    _seed_rugger(svc, wallet)

    profile = svc.get_profile(wallet)
    assert "ruggers" in profile["classifications"]
    assert profile["is_rugger"] is True
    board = svc.get_leaderboard("ruggers")
    assert any(p["wallet"] == wallet for p in board)


def test_market_mover_on_small_cap(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    wallet = "5DAAnrj7VHTznn2AWBemMuyVRZ6xZVzgfP8hCskoy4Eccg4"

    svc.record_event(
        wallet, 42, "buy", 50000.0,
        timestamp="2026-07-01T08:00:00+00:00",
        market_cap_rank=15,
        total_stake_tao=100000.0,
    )
    svc.record_event(
        wallet, 42, "sell", 50000.0,
        timestamp="2026-07-03T08:00:00+00:00",
        exit_price=1.3,
        entry_price=1.0,
        market_cap_rank=15,
        total_stake_tao=100000.0,
    )
    svc.record_event(
        wallet, 42, "buy", 50000.0,
        timestamp="2026-07-05T08:00:00+00:00",
        market_cap_rank=15,
        total_stake_tao=100000.0,
    )
    svc.record_event(
        wallet, 42, "sell", 50000.0,
        timestamp="2026-07-07T08:00:00+00:00",
        exit_price=1.4,
        entry_price=1.0,
        market_cap_rank=15,
        total_stake_tao=100000.0,
    )

    profile = svc.get_profile(wallet)
    assert profile["avg_impact_score"] > 0
    assert "market_movers" in profile["classifications"]


def test_rotator_multi_subnet(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    wallet = "5HGjWAeFDfFCWPsjFQdVV8M6zmkwDHWi77WcGo9pRn3GTqPC"

    for nuid in (1, 2, 3, 4):
        svc.record_event(wallet, nuid, "buy", 100.0, timestamp=f"2026-07-0{nuid}T08:00:00+00:00")
        svc.record_event(wallet, nuid, "sell", 100.0, timestamp=f"2026-07-0{nuid}T20:00:00+00:00", exit_price=1.1, entry_price=1.0)

    profile = svc.get_profile(wallet)
    assert len(profile["subnets"]) >= 4
    assert "rotators" in profile["classifications"]


def test_alerts_rugger_and_follow(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)

    rugger = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
    alpha = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"

    _seed_rugger(svc, rugger)
    _seed_alpha_whale(svc, alpha)

    svc.record_event(rugger, 99, "buy", 300.0, timestamp="2026-07-10T00:00:00+00:00")
    svc.record_event(alpha, 88, "buy", 400.0, timestamp="2026-07-10T00:00:00+00:00")

    alerts = svc.get_active_alerts()
    assert any(a["wallet"] == rugger for a in alerts["rugger_alerts"])
    assert any(a["wallet"] == alpha for a in alerts["follow_alerts"])


def test_subnet_flow(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    wallet = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
    _seed_rugger(svc, wallet)
    svc.record_event(wallet, 7, "buy", 250.0, timestamp="2026-07-10T00:00:00+00:00")

    flow = svc.get_subnet_flow(7)
    assert flow["avoid_follow"] is True
    assert len(flow["by_classification"]["ruggers"]) == 1


def test_all_leaderboards(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    boards = svc.get_all_leaderboards(limit=10)
    assert set(boards.keys()) == set(TRACKING_DIMENSIONS)


def test_detect_flow_signals_honest_empty(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    payload = svc.detect_flow_signals()
    assert payload["data_available"] is False
    assert payload["signals"] == []


def test_detect_flow_signals_accumulation_flip(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    now = datetime.now(timezone.utc)
    wallet = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    svc.record_event(
        wallet,
        64,
        "sell",
        120.0,
        timestamp=(now - timedelta(hours=36)).isoformat(),
        subnet_name="Chutes",
    )
    svc.record_event(
        wallet,
        64,
        "buy",
        200.0,
        timestamp=(now - timedelta(hours=6)).isoformat(),
        subnet_name="Chutes",
    )

    payload = svc.detect_flow_signals(hours=24)
    assert payload["data_available"] is True
    flips = [s for s in payload["signals"] if s.get("kind") == "flow_flip"]
    assert any(s["netuid"] == 64 and s["flip_direction"] == "accumulation" for s in flips)


@pytest.mark.parametrize(
    "chain_names, expected",
    [({"64": "OnChain"}, "OnChain"), ({}, "SN64")],
)
def test_flow_signal_keeps_a_name_when_named_event_left_the_window(
    whale_paths, monkeypatch, chain_names, expected
):
    from internal import subnet_names

    monkeypatch.setattr(subnet_names, "_chain_names", lambda: {int(k): v for k, v in chain_names.items()})
    monkeypatch.setattr(subnet_names, "_load_name_overrides", lambda: {})
    monkeypatch.setattr(subnet_names, "_load_local_registry", lambda: {})
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    now = datetime.now(timezone.utc)
    wallet = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    svc.record_event(wallet, 64, "buy", 200.0, timestamp=(now - timedelta(hours=72)).isoformat(), subnet_name="Chutes")
    svc.record_event(wallet, 64, "buy", 200.0, timestamp=(now - timedelta(hours=6)).isoformat())

    signals = svc.detect_flow_signals(hours=24)["signals"]
    assert [s["subnet_name"] for s in signals if s["netuid"] == 64] == [expected]


def test_day_move_highlights_biggest_tao_and_slip(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    now = datetime.now(timezone.utc)
    big = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    thin = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"

    # Larger TAO on deep float
    svc.record_event(
        big,
        7,
        "buy",
        5000.0,
        timestamp=(now - timedelta(hours=2)).isoformat(),
        total_stake_tao=1_000_000.0,
    )
    # Smaller TAO but huge vs thin float → wins slip
    svc.record_event(
        thin,
        7,
        "buy",
        800.0,
        timestamp=(now - timedelta(hours=1)).isoformat(),
        total_stake_tao=10_000.0,
    )
    # Outside window — ignored
    svc.record_event(
        big,
        7,
        "buy",
        50_000.0,
        timestamp=(now - timedelta(hours=30)).isoformat(),
        total_stake_tao=10_000.0,
    )

    out = svc.day_move_highlights(7, hours=24.0)
    assert out["biggest_tao"]["amount_tao"] == 5000.0
    assert out["biggest_tao"]["wallet"] == big
    assert out["biggest_slip"]["wallet"] == thin
    assert out["biggest_slip"]["slip_pct"] == 8.0
    assert out["same_event"] is False
    assert len(out["chips"]) == 2
    assert out["chips"][0].startswith("Day whale")
    assert out["chips"][1].startswith("Biggest slip")


def test_day_move_highlights_same_event_one_chip(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    now = datetime.now(timezone.utc)
    wallet = "5DAAnrj7VHTznn2AWBemMuyVRZ6xZVzgfP8hCskoy4Eccg4"
    svc.record_event(
        wallet,
        9,
        "sell",
        1200.0,
        timestamp=(now - timedelta(hours=3)).isoformat(),
        total_stake_tao=40_000.0,
    )
    out = svc.day_move_highlights(9, liquidity_tao=40_000.0, hours=24.0)
    assert out["same_event"] is True
    assert len(out["chips"]) == 1
    assert "Day whale" in out["chips"][0]
    assert "% float" in out["chips"][0]


def test_day_move_highlights_falls_back_to_7d(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    now = datetime.now(timezone.utc)
    wallet = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    svc.record_event(
        wallet,
        11,
        "buy",
        900.0,
        timestamp=(now - timedelta(hours=36)).isoformat(),
        total_stake_tao=50_000.0,
    )
    out = svc.day_move_highlights(11, hours=24.0)
    assert out["hours"] == 168.0
    assert out["biggest_tao"]["amount_tao"] == 900.0
    assert out["chips"]


def test_batch_defers_single_save(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    with _commits(svc) as commits:
        with svc.batch():
            for i in range(5):
                svc.record_event(
                    f"5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQ{i}",
                    1,
                    "buy",
                    100.0,
                    timestamp=f"2026-07-01T08:00:{i:02d}+00:00",
                    tx_hash=f"hash-{i}",
                )
    assert len(commits) == 1
    assert len(_events(svc)) == 5


def test_idempotent_replay_by_tx_hash(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    wallet = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    ts = datetime.now(timezone.utc).isoformat()
    kwargs = {
        "wallet": wallet,
        "netuid": 3,
        "side": "buy",
        "amount_tao": 120.0,
        "timestamp": ts,
        "tx_hash": "same-tx",
    }
    first = svc.record_event(**kwargs)
    second = svc.record_event(**kwargs)
    assert first["status"] == "recorded"
    assert second["status"] == "ignored"
    assert second["reason"] == "duplicate"
    assert len(_events(svc)) == 1
    assert svc.summary()["stats"]["closed_trades"] == 0


def test_retention_prunes_old_events_only(whale_paths, monkeypatch):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    now = datetime.now(timezone.utc)
    svc.record_event("old", 1, "buy", 50.0, timestamp=(now - timedelta(days=120)).isoformat())
    svc.record_event("old", 1, "sell", 50.0, timestamp=(now - timedelta(days=119)).isoformat())
    monkeypatch.setenv("WHALE_EVENT_RETENTION_DAYS", "30")
    svc.record_event("new", 2, "buy", 60.0, timestamp=now.isoformat(), tx_hash="keep-me")
    assert [e["tx_hash"] for e in _events(svc)] == ["keep-me"]
    assert svc.get_profile("old")["closed_trades"] == 1


def test_record_event_naive_iso_timestamp_with_retention(whale_paths, monkeypatch):
    from fastapi.testclient import TestClient

    config, data = whale_paths
    monkeypatch.setenv("WHALE_EVENT_RETENTION_DAYS", "90")
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    wallet = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    recent_naive = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    out = svc.record_event(
        wallet, 1, "buy", 100.0, timestamp=recent_naive, tx_hash="naive-recent"
    )
    assert out["status"] == "recorded"

    old_naive = (datetime.now(timezone.utc) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%S")
    ignored = svc.record_event(
        wallet, 1, "sell", 100.0, timestamp=old_naive, tx_hash="naive-stale"
    )
    assert ignored["status"] == "ignored"
    assert ignored["reason"] == "older_than_retention"

    from fastapi import FastAPI

    from internal.whales.routes import whales_router

    monkeypatch.setattr("internal.whales.routes.get_whale_service", lambda: svc)
    app = FastAPI()
    app.include_router(whales_router)

    with TestClient(app) as client:
        resp = client.post(
            "/api/whales/events",
            json={
                "wallet": wallet,
                "netuid": 2,
                "side": "buy",
                "amount_tao": 100.0,
                "timestamp": recent_naive,
                "tx_hash": "naive-api",
            },
        )
    assert resp.status_code == 200
    assert resp.json().get("status") == "recorded"
    assert any(e["tx_hash"] == "naive-api" for e in _events(svc))


def test_old_event_reingest_ignored_after_retention_prune(whale_paths, monkeypatch):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    monkeypatch.setenv("WHALE_EVENT_RETENTION_DAYS", "30")
    wallet = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(days=1)).isoformat()
    old_ts = (now - timedelta(days=120)).isoformat()

    svc.record_event(wallet, 7, "buy", 100.0, timestamp=recent_ts, tx_hash="recent-open")
    pos_key = f"{wallet}:7"
    assert pos_key in {f"{p['wallet']}:{p['netuid']}" for p in svc._positions()}

    replay = svc.record_event(
        wallet,
        7,
        "sell",
        100.0,
        timestamp=old_ts,
        tx_hash="stale-scanner-row",
    )
    assert replay["status"] == "ignored"
    assert replay["reason"] == "older_than_retention"
    assert pos_key in {f"{p['wallet']}:{p['netuid']}" for p in svc._positions()}
    assert len(_events(svc)) == 1


def test_loads_legacy_indented_file(whale_paths, monkeypatch):
    config, data = whale_paths
    payload = {
        "updated_at": "2026-07-01T00:00:00+00:00",
        "events": [
            {
                "wallet": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
                "netuid": 9,
                "side": "buy",
                "amount_tao": 25.0,
                "timestamp": "2026-07-01T08:00:00+00:00",
            }
        ],
        "open_positions": {},
        "profiles": {},
        "closed_trades": [],
    }
    Path(data).write_text(json.dumps(payload, indent=2))
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    assert len(_events(svc)) == 1


def test_singleton_threads_keep_all_events(whale_paths, tmp_path):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    base = datetime.now(timezone.utc)

    def worker(start: int):
        for i in range(10):
            svc.record_event(
                f"5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQ{start + i}",
                1,
                "buy",
                50.0,
                timestamp=(base + timedelta(seconds=start + i)).isoformat(),
                tx_hash=f"t-{start}-{i}",
            )

    threads = [threading.Thread(target=worker, args=(n * 10,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_events(svc)) == 20


def test_two_process_same_path_no_lost_updates(whale_paths):
    config, data = whale_paths
    ctx = mp.get_context("spawn")
    workers = [
        ctx.Process(target=_mp_record_whale_events, args=(config, data, "a")),
        ctx.Process(target=_mp_record_whale_events, args=(config, data, "b")),
    ]
    for proc in workers:
        proc.start()
    for proc in workers:
        proc.join()
    assert all(proc.exitcode == 0 for proc in workers)
    assert len(_events(WhaleIntelligenceService(config_path=config, data_path=data))) == 20


def test_scan_subnet_batch_one_save(whale_paths, monkeypatch):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    ts = datetime.now(timezone.utc).isoformat()
    rows = [
        {
            "coldkey": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
            "amount": "20000000000",
            "direction": "stake",
            "timestamp": ts,
            "tx_hash": f"row-{i}",
        }
        for i in range(3)
    ]
    monkeypatch.setattr(
        "internal.whales.scanner._fetch_delegation_rows",
        lambda netuid: rows,
    )
    with _commits(svc) as commits:
        scan_subnet_delegations(7, service=svc)
    assert len(commits) == 1
    assert len(_events(svc)) == 3


def test_import_keeps_every_row_once_and_leaves_the_file(whale_paths):
    config, data = whale_paths
    event = {"wallet": "w", "netuid": 9, "side": "buy", "amount_tao": 25.0, "timestamp": "2026-07-01T08:00:00+00:00"}
    Path(data).write_text(json.dumps({
        "updated_at": "2026-07-01T00:00:00+00:00",
        "events": [event],
        "open_positions": {"w:9": {"wallet": "w", "netuid": 9, "entry_ts": event["timestamp"], "amount_tao": 25.0}},
        "profiles": {"w": {"wallet": "w", "rug_count": 2}},
        "closed_trades": [{"wallet": "w"}, {"wallet": "w"}],
    }))
    before = Path(data).read_bytes()
    for _ in range(2):
        svc = WhaleIntelligenceService(config_path=config, data_path=data)
        summary = svc.summary()
        assert summary["updated_at"] == "2026-07-01T00:00:00+00:00"
        assert {k: summary["stats"][k] for k in ("total_events", "open_positions", "total_wallets_tracked", "closed_trades")} == {
            "total_events": 1, "open_positions": 1, "total_wallets_tracked": 1, "closed_trades": 2,
        }
    assert svc.record_rug_alert("w", 9) == 3
    assert WhaleIntelligenceService(config_path=config, data_path=data).get_rug_count("w") == 3
    assert Path(data).read_bytes() == before


def test_leaderboard_ties_keep_first_seen_order_after_an_update(whale_paths):
    config, data = whale_paths
    tied = {"classifications": ["ruggers"], "scores": {"rugger_risk": 0.9}, "closed_trades": 3}
    Path(data).write_text(json.dumps({"profiles": {w: {"wallet": w, **tied} for w in ("first", "second")}}))
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    svc.record_rug_alert("first", 1)
    assert [p["wallet"] for p in svc.get_leaderboard("ruggers")] == ["first", "second"]


def test_broken_json_starts_empty_and_is_not_overwritten(whale_paths):
    config, data = whale_paths
    Path(data).write_text("{broken")
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    assert svc.record_event("w", 1, "buy", 50.0)["status"] == "recorded"
    assert Path(data).read_text() == "{broken"


@pytest.mark.parametrize("outer, inner", [("transaction", "batch"), ("batch", "transaction")])
def test_nested_writes_are_one_all_or_nothing_commit(whale_paths, outer, inner):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    with pytest.raises(RuntimeError):
        with getattr(svc, outer)():
            with getattr(svc, inner)():
                svc.record_event("w", 1, "buy", 50.0)
                assert len(_events(svc)) == 1, "a read inside the write sees its rows"
            raise RuntimeError("stop")
    assert _events(svc) == []
    assert svc.record_event("w", 1, "buy", 50.0)["status"] == "recorded"


def test_an_event_that_fails_halfway_leaves_nothing_and_the_rest_of_the_scan_stays(whale_paths, monkeypatch):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    rows = [
        {"coldkey": wallet, "amount_tao": 50.0, "direction": side, "tx_hash": tx}
        for wallet, side, tx in (("wallet-first", "stake", "a"), ("w" * 8, "unstake", "b"), ("wallet-last", "stake", "c"))
    ]
    svc.record_event("w" * 8, 7, "buy", 50.0, tx_hash="opened-before")
    monkeypatch.setattr("internal.whales.scanner._fetch_delegation_rows", lambda netuid: rows)
    with patch.object(svc, "_update_profile", side_effect=sqlite3.OperationalError("disk")):
        result = scan_subnet_delegations(7, service=svc)
    assert (result["ingested"], result["skipped"]) == (2, 1)
    assert [e["tx_hash"] for e in _events(svc)] == ["opened-before", "a", "c"]
    assert svc.summary()["stats"]["closed_trades"] == 0
    assert ("w" * 8) in {p["wallet"] for p in svc._positions()}


def test_a_full_disk_fails_the_whole_scan_and_saves_nothing(whale_paths, monkeypatch):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    svc.record_event("saved-before", 7, "buy", 50.0, tx_hash="before")
    rows = [
        {"coldkey": wallet, "amount_tao": 50.0, "direction": "stake", "tx_hash": wallet}
        for wallet in ("fits-first", "x" * 200_000, "fits-last")
    ]
    monkeypatch.setattr("internal.whales.scanner._fetch_delegation_rows", lambda netuid: rows)
    with db_conn(svc.db_path) as conn:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count={pages + 5}")
    with pytest.raises(sqlite3.OperationalError, match="rolled back"):
        scan_subnet_delegations(7, service=svc)
    assert [e["tx_hash"] for e in _events(svc)] == ["before"]
    with db_conn(svc.db_path) as conn:
        conn.execute("PRAGMA max_page_count=1000000")
    assert scan_subnet_delegations(7, service=svc)["ingested"] == 3


def test_multi_table_readers_see_one_snapshot_across_concurrent_writes(whale_paths, monkeypatch):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    now = datetime.now(timezone.utc)
    with svc.transaction():
        svc._insert_event(
            svc._tx.conn,
            "ev-prev",
            {"wallet": "w", "netuid": 7, "side": "sell", "amount_tao": 80.0, "timestamp": (now - timedelta(hours=30)).isoformat()},
        )
        svc._insert_event(
            svc._tx.conn,
            "ev-cur",
            {"wallet": "w", "netuid": 7, "side": "buy", "amount_tao": 120.0, "timestamp": (now - timedelta(hours=2)).isoformat()},
        )
        svc._put_position(svc._tx.conn, "w:7", {"wallet": "w", "netuid": 7, "amount_tao": 50.0})
        svc._put_profile(
            svc._tx.conn,
            "w",
            {"wallet": "w", "classifications": ["ruggers"], "scores": {"rugger_risk": 0.9}},
        )

    def wipe_from_other_conn():
        with sqlite3.connect(svc.db_path) as other:
            other.execute("DELETE FROM open_positions")
            other.execute("DELETE FROM events")
            other.execute("DELETE FROM profiles")

    # 1. discount_score: wipe between get_subnet_flow and get_profile
    orig_flow = svc.get_subnet_flow
    monkeypatch.setattr(svc, "get_subnet_flow", lambda n: (res := orig_flow(n), wipe_from_other_conn())[0])
    adj, meta = svc.discount_score(7, 1.0)
    assert meta["adjusted"] is True and meta["max_risk_score"] == 0.9 and adj < 1.0
    monkeypatch.undo()

    # Re-seed for remaining snapshot checks
    with svc.transaction():
        svc._insert_event(
            svc._tx.conn,
            "ev-prev",
            {"wallet": "w", "netuid": 7, "side": "sell", "amount_tao": 80.0, "timestamp": (now - timedelta(hours=30)).isoformat()},
        )
        svc._insert_event(
            svc._tx.conn,
            "ev-cur",
            {"wallet": "w", "netuid": 7, "side": "buy", "amount_tao": 120.0, "timestamp": (now - timedelta(hours=2)).isoformat()},
        )
        svc._put_position(svc._tx.conn, "w:7", {"wallet": "w", "netuid": 7, "amount_tao": 50.0})
        svc._put_profile(
            svc._tx.conn,
            "w",
            {"wallet": "w", "classifications": ["ruggers"], "scores": {"rugger_risk": 0.9}},
        )

    # 2. detect_flow_signals: wipe right after events_since; open_positions must still match snapshot
    orig_ev = svc.events_since
    monkeypatch.setattr(svc, "events_since", lambda since, n=None: (res := orig_ev(since, n), wipe_from_other_conn())[0])
    sig_payload = svc.detect_flow_signals(24)
    assert sig_payload["signals"] and sig_payload["signals"][0]["rugger_count"] == 1
    monkeypatch.undo()

    # 3. summary: wipe right before _ledger_honesty; data_available must still match counts
    with svc.transaction():
        svc._put_profile(svc._tx.conn, "w", {"wallet": "w", "classifications": ["ruggers"]})
    orig_honesty = svc._ledger_honesty
    monkeypatch.setattr(svc, "_ledger_honesty", lambda: (wipe_from_other_conn(), orig_honesty())[1])
    snap = svc.summary()
    assert snap["stats"]["total_wallets_tracked"] == 1 and snap["data_available"] is True
    monkeypatch.undo()
    assert svc.get_active_alerts()["total"] == 0


@pytest.mark.parametrize("payload", ["[]", "null", '"bad"', "123", '{ "events": "bad", "profiles": ["bad"], "open_positions": [] }'])
def test_non_object_or_malformed_json_starts_empty_and_preserves_file(whale_paths, payload):
    config, data = whale_paths
    Path(data).write_text(payload, encoding="utf-8")
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    assert svc.summary()["stats"]["total_events"] == 0
    assert svc.record_event("w", 1, "buy", 50.0)["status"] == "recorded"
    assert Path(data).read_text(encoding="utf-8") == payload


def test_corrupt_database_fails_loudly_and_recovers_once_removed(whale_paths):
    config, data = whale_paths
    payload = json.dumps({"profiles": {"w": {"wallet": "w"}}})
    Path(data).write_text(payload, encoding="utf-8")
    db = Path(data).with_suffix(".db")
    db.write_bytes(b"not a database " * 100)
    with pytest.raises(sqlite3.DatabaseError):
        WhaleIntelligenceService(config_path=config, data_path=data)
    assert db.read_bytes() == b"not a database " * 100
    db.unlink()
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    assert svc.get_profile("w") == {"wallet": "w"}
    assert Path(data).read_text(encoding="utf-8") == payload


def test_relative_and_absolute_paths_share_one_connection(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with db_conn("shared.db") as first:
        pass
    with db_conn(str(tmp_path / "shared.db")) as second:
        pass
    assert first is second


def test_import_keeps_one_of_two_identical_events(whale_paths):
    config, data = whale_paths
    ev = {"wallet": "w", "netuid": 1, "side": "buy", "amount_tao": 50.0, "tx_hash": "dup",
          "timestamp": datetime.now(timezone.utc).isoformat()}
    Path(data).write_text(json.dumps({"events": [ev, ev]}), encoding="utf-8")
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    assert svc.summary()["stats"]["total_events"] == 1


def test_service_creates_missing_parent_directory(tmp_path):
    data = tmp_path / "nested" / "dir" / "whale_intelligence.json"
    cfg = tmp_path / "whales.json"
    svc = WhaleIntelligenceService(config_path=str(cfg), data_path=str(data))
    assert svc.record_event("w", 1, "buy", 50.0)["status"] == "recorded"
    assert Path(svc.db_path).exists()


def test_savepoint_rollback_does_not_leak_dirty_flag(whale_paths, monkeypatch):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    svc.record_event("w1", 1, "buy", 50.0, tx_hash="seed")
    ts_before = svc.summary()["updated_at"]
    monkeypatch.setattr(svc, "_put_position", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("sp_boom")))
    with svc.transaction():
        with pytest.raises(RuntimeError, match="sp_boom"):
            svc.record_event("w2", 1, "buy", 50.0, tx_hash="fail")
    assert svc.summary()["updated_at"] == ts_before


def test_missing_json_at_deploy_does_not_get_overwritten_after_rollback(whale_paths):
    config, data = whale_paths
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    svc.record_event("w1", 1, "buy", 50.0, tx_hash="new1")
    svc.record_rug_alert("w1", 1)
    # Simulate rollback release creating whale_intelligence.json with stale profile
    Path(data).write_text(
        json.dumps({
            "events": [{"wallet": "rb", "netuid": 2, "side": "buy", "amount_tao": 60.0, "timestamp": datetime.now(timezone.utc).isoformat()}],
            "profiles": {"w1": {"wallet": "w1", "rug_count": 0}},
            "updated_at": "2026-01-01T00:00:00+00:00",
        }),
        encoding="utf-8",
    )
    svc2 = WhaleIntelligenceService(config_path=config, data_path=data)
    assert svc2.get_rug_count("w1") == 1
    assert svc2.summary()["updated_at"] != "2026-01-01T00:00:00+00:00"


def test_boot_script_isolates_whale_error_from_predictions_import(tmp_path, monkeypatch):
    import scripts.import_predictions_once as boot_mod
    called = []
    monkeypatch.setattr(boot_mod, "get_whale_service", lambda: (_ for _ in ()).throw(RuntimeError("whale_fail")))
    monkeypatch.setattr(boot_mod, "import_if_changed", lambda p: called.append(p))
    rc = boot_mod.main()
    assert rc == 1
    assert called == [boot_mod.PREDICTIONS_PATH]


def test_rugger_watchlist_default_reuses_whale_singleton(tmp_path, monkeypatch):
    from internal.ruggers.watchlist import RuggerWatchlist
    monkeypatch.setenv("WHALES_DATA_PATH", str(tmp_path / "intel.json"))
    monkeypatch.setattr(WhaleIntelligenceService, "_singleton", None)
    w1 = RuggerWatchlist()
    w2 = RuggerWatchlist()
    assert w1._service is w2._service
    assert w1._service is WhaleIntelligenceService()


def test_import_double_check_inside_tx_prevents_duplicate_closed_trades(whale_paths, monkeypatch):
    config, data = whale_paths
    Path(data).write_text(
        json.dumps({"closed_trades": [{"wallet": "w1"}, {"wallet": "w2"}]}),
        encoding="utf-8",
    )
    svc = WhaleIntelligenceService(config_path=config, data_path=data)
    # Simulate a second caller that bypassed the pre-check before the first finished importing
    orig_read = svc._read
    first_call = {"seen": False}

    class _FakeConn:
        def execute(self, sql, *a):
            class _Cur:
                def fetchone(self_inner):
                    return None
            return _Cur()

    from contextlib import contextmanager
    @contextmanager
    def _bypass_precheck():
        if not first_call["seen"]:
            first_call["seen"] = True
            yield _FakeConn()
            return
        with orig_read() as c:
            yield c

    monkeypatch.setattr(svc, "_read", _bypass_precheck)
    svc._import_json_once()
    monkeypatch.undo()
    assert svc.summary()["stats"]["closed_trades"] == 2


def _leg(netuid, amount=100.0, tx="0xabc", wallet="w1", side="buy", ts=None):
    return {
        "wallet": wallet,
        "netuid": netuid,
        "side": side,
        "amount_tao": amount,
        "tx_hash": tx,
        "timestamp": ts if ts is not None else datetime.now(timezone.utc).isoformat(),
    }


def _netuids(svc):
    old = datetime.now(timezone.utc) - timedelta(days=30)
    return sorted(e["netuid"] for e in svc.events_since(old))


def test_each_leg_of_one_transaction_is_recorded_once(tmp_path):
    svc = WhaleIntelligenceService(data_path=str(tmp_path / "w.json"))
    for netuid in (1, 2, 1):
        svc.record_event("w1", netuid, "buy", 100.0, tx_hash="0xabc")
    svc.record_event("w2", 1, "buy", 100.0, tx_hash="0xabc")
    svc.record_event("w1", 1, "sell", 100.0, tx_hash="0xabc")
    svc.record_event("w1", 1, "buy", 100.00001, tx_hash="0xabc")
    assert _netuids(svc) == [1, 1, 1, 2]


def test_import_keeps_every_leg_of_one_transaction(tmp_path):
    path = tmp_path / "w.json"
    legs = [_leg(1), _leg(2), _leg(1, 250.0), _leg(1)]
    path.write_text(json.dumps({"events": legs}))
    assert _netuids(WhaleIntelligenceService(data_path=str(path))) == [1, 1, 2]


def test_boot_restores_legs_the_hash_only_key_dropped_once(tmp_path, caplog):
    import logging

    path = tmp_path / "w.json"
    stale_ts = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    legs = [
        _leg(1),
        _leg(2),
        _leg(3),
        _leg(4, tx=None),
        _leg(5, ts=stale_ts),
    ]
    path.write_text(json.dumps({"events": legs, "open_positions": {"w1:1": {"netuid": 1}}}))
    svc = WhaleIntelligenceService(data_path=str(path))
    db = sqlite3.connect(svc.db_path)
    db.execute("DELETE FROM events WHERE netuid <> 1")
    db.execute("UPDATE events SET event_key='tx:0xabc'")
    db.execute("DELETE FROM meta WHERE key='tx_leg_keys'")
    db.execute("DELETE FROM open_positions")
    db.commit()
    db.close()

    with caplog.at_level(logging.WARNING, logger="internal.whales.service"):
        again = WhaleIntelligenceService(data_path=str(path))
    assert _netuids(again) == [1, 2, 3]
    assert again.summary()["stats"]["open_positions"] == 0
    assert any("restored" in rec.getMessage() and ": 2" in rec.getMessage() for rec in caplog.records)
    assert again.record_event("w1", 1, "buy", 100.0, tx_hash="0xabc")["reason"] == "duplicate"
    db = sqlite3.connect(svc.db_path)
    db.execute("DELETE FROM events WHERE netuid = 3")
    db.commit()
    db.close()
    assert _netuids(WhaleIntelligenceService(data_path=str(path))) == [1, 2]


def test_event_key_normalizes_wallet_side_tx_and_no_hash_amount(tmp_path):
    path = tmp_path / "w.json"
    ts = datetime.now(timezone.utc).isoformat()
    path.write_text(json.dumps({
        "events": [
            {"wallet": " w1 ", "netuid": 1, "side": "stake", "amount_tao": 100.0, "tx_hash": "0xABC", "timestamp": ts},
            {"wallet": "w1", "netuid": 2, "side": "buy", "amount_tao": 100.123456, "timestamp": ts},
            {"wallet": "w1", "netuid": None, "side": "buy", "amount_tao": 50.0, "tx_hash": "0xdef", "timestamp": ts},
        ]
    }))
    svc = WhaleIntelligenceService(data_path=str(path))
    assert svc.record_event("w1", 1, "buy", 100.0, timestamp=ts, tx_hash="0xabc")["reason"] == "duplicate"
    assert svc.record_event("w1", 2, "buy", 100.123456, timestamp=ts)["reason"] == "duplicate"
    assert svc.summary()["stats"]["total_events"] == 3


def test_boot_restore_handles_rollback_collision_and_corrupt_json(tmp_path):
    path = tmp_path / "w.json"
    ev = _leg(1, tx="0xabc")
    path.write_text(json.dumps({"events": [ev, _leg(2, tx="0xabc")]}))
    svc = WhaleIntelligenceService(data_path=str(path))

    db = sqlite3.connect(svc.db_path)
    db.execute("DELETE FROM meta WHERE key='tx_leg_keys'")
    db.execute("DELETE FROM events WHERE netuid = 2")
    db.execute("UPDATE events SET event_key='tx:0xabc'")
    db.commit()
    db.close()

    path.write_text("{corrupt")
    degraded = WhaleIntelligenceService(data_path=str(path))
    assert degraded.record_event("w1", 1, "buy", 100.0, tx_hash="0xabc")["reason"] == "duplicate"

    db = sqlite3.connect(svc.db_path)
    db.execute(
        "INSERT INTO events(event_key, netuid, ts, body) VALUES (?,?,?,?)",
        ("tx:0xabc", 1, datetime.now(timezone.utc).timestamp(), json.dumps(ev)),
    )
    db.commit()
    db.close()

    path.write_text(json.dumps({"events": [ev, _leg(2, tx="0xabc")]}))
    recovered = WhaleIntelligenceService(data_path=str(path))
    assert _netuids(recovered) == [1, 2]
    assert recovered.summary()["stats"]["total_events"] == 2


def test_boot_rekeys_rows_old_code_wrote_during_a_rollback(tmp_path):
    path = tmp_path / "w.json"
    svc = WhaleIntelligenceService(data_path=str(path))
    svc.record_event("w1", 1, "buy", 100.0, tx_hash="0xabc")
    db = sqlite3.connect(svc.db_path)
    db.execute("INSERT INTO events(event_key,netuid,ts,body) SELECT 'tx:0xabc',netuid,ts,body FROM events")
    db.commit()
    db.close()
    again = WhaleIntelligenceService(data_path=str(path))
    assert again.summary()["stats"]["total_events"] == 1
