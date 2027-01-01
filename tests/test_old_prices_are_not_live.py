"""A saved price counts as live only while the job that saves it is still running."""

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

from fetchers import taomarketcap
from internal import freshness, live_subnets, subnet_universe
from internal.council import pump_overlay, resolver, resolver_scheduler, weights
from internal.judges import council_routes
from internal.learning import predictions_store
from internal.subnet_universe import SubnetUniverseProvider, UniverseSnapshot


def _ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def isolate_data_paths(tmp_path, monkeypatch):
    for module, name in ((resolver, "PREDICTIONS_PATH"), (resolver, "PRICE_CACHE_PATH"), (weights, "SOUL_MAP_PATH")):
        monkeypatch.setattr(module, name, str(tmp_path / f"{name}.json"))


@pytest.fixture
def chain_cache(monkeypatch, tmp_path):
    path = tmp_path / "live_subnets.json"
    monkeypatch.setattr(live_subnets, "_cache_path", lambda: str(path))
    monkeypatch.setattr(live_subnets, "_registry_list", lambda: [])

    def write(synced_at):
        rows = [{"netuid": n, "price": 5.0, "live": True} for n in (1, 2, 3)]
        path.write_text(json.dumps({"synced_at": synced_at, "count": 3, "subnets": rows}))

    return write


@pytest.mark.parametrize(
    "synced_at",
    [None, "not a date", _ago(live_subnets.MAX_STALE_SECONDS + 60)],
    ids=["undated", "unreadable date", "old"],
)
def test_an_old_or_undated_chain_sync_has_no_live_rows(chain_cache, synced_at):
    chain_cache(synced_at)
    assert live_subnets.get_live_subnets() == []
    assert live_subnets.read_live_cache_probe()["stale"] is True


def test_a_recent_chain_sync_is_live(chain_cache):
    chain_cache(_ago(60))
    assert [r["netuid"] for r in live_subnets.get_live_subnets()] == [1, 2, 3]
    assert live_subnets.read_live_cache_probe()["stale"] is False


def test_the_resolver_never_grades_on_an_old_chain_price(chain_cache):
    chain_cache(_ago(60))
    assert resolver.fetch_prices(resolver_scheduler._default_subnets())[1] == 5.0
    chain_cache(_ago(86400))
    assert resolver.fetch_prices(resolver_scheduler._default_subnets()) == {}


def _provider(tmp_path, resolved_at, status="ok"):
    provider = SubnetUniverseProvider(persist_file=str(tmp_path / "universe.json"))
    provider.replace_snapshot_for_tests(
        UniverseSnapshot(
            netuids=(1,),
            rows=({"netuid": 1, "price": 5.0, "source": "taomarketcap", "live": True},),
            resolved_at=resolved_at,
            status=status,
            degraded=False,
        )
    )
    return provider


@pytest.mark.parametrize("writer", [True, False])
def test_a_snapshot_nobody_refreshes_goes_stale(monkeypatch, tmp_path, writer):
    monkeypatch.setattr(subnet_universe, "is_universe_refresh_writer", lambda: writer)
    old = _provider(tmp_path, _ago(subnet_universe.SNAPSHOT_MAX_AGE_SECONDS + 60)).get_snapshot()
    assert old.rows[0]["stale"] is True and old.rows[0]["price"] == 5.0
    assert old.rows[0]["live"] is False
    assert (old.status, old.degraded, old.netuids) == ("degraded", True, (1,))
    fresh = _provider(tmp_path, _ago(60)).get_snapshot()
    assert "stale" not in fresh.rows[0] and fresh.status == "ok"


def test_a_crash_in_the_first_refresh_does_not_end_the_refresh_loop(monkeypatch, tmp_path):
    provider = _provider(tmp_path, _ago(60))
    calls = []

    class Stop(BaseException):
        pass

    def refresh():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("first refresh crashed")
        raise Stop

    monkeypatch.setattr(provider, "refresh_once", refresh)
    monkeypatch.setattr(subnet_universe.time, "sleep", lambda _s: None)
    with pytest.raises(Stop):
        provider._refresh_loop()
    assert len(calls) == 2


def test_naive_utc_and_future_synced_at_are_stale(chain_cache):
    naive_old = (datetime.now(timezone.utc) - timedelta(hours=7)).replace(tzinfo=None).isoformat()
    chain_cache(naive_old)
    assert live_subnets.get_live_subnets() == []
    assert live_subnets.read_live_cache_probe()["stale"] is True

    future_ts = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    chain_cache(future_ts)
    assert live_subnets.get_live_subnets() == []
    assert live_subnets.read_live_cache_probe()["stale"] is True


def test_future_universe_resolved_at_goes_stale(monkeypatch, tmp_path):
    monkeypatch.setattr(subnet_universe, "is_universe_refresh_writer", lambda: True)
    future_ts = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    snap = _provider(tmp_path, future_ts).get_snapshot()
    assert snap.status == "degraded"
    assert snap.degraded is True
    assert snap.rows[0]["stale"] is True


def test_an_expired_pick_is_never_graded_on_the_price_of_a_later_day(monkeypatch, isolate_data_paths):
    def z(hours):
        return _ago(hours * 3600).replace("+00:00", "Z")

    row = {
        "id": "late", "netuid": 7, "name": "SN7", "direction": "up", "predicted_pct": 5.0,
        "reference_price": 10.0, "horizon_type": "hour", "horizon_hours": 1,
        "created_at": z(13), "resolve_at": z(12),
        "status": "expired", "outcome": "expired", "retirement_reason": "missing_price_at_horizon",
    }
    predictions_store.save_predictions({"predictions": [], "resolved": [row], "stats": {}}, path=resolver.PREDICTIONS_PATH)
    monkeypatch.setattr(resolver, "hydrate_candles_for_netuid", lambda *_a, **_k: False)
    resolver.resolve_due_predictions([{"netuid": n, "price": 15.0} for n in (7, 8)])
    saved = predictions_store.load_predictions(path=resolver.PREDICTIONS_PATH)["resolved"][0]
    assert (saved["outcome"], saved.get("resolved_price")) == ("expired", None)


def test_picks_too_old_to_grade_do_not_use_up_the_retry_limit(monkeypatch, isolate_data_paths):
    def row(i, reason):
        return {
            "id": f"r{i}", "netuid": 7, "direction": "up", "reference_price": 10.0, "horizon_type": "hour",
            "horizon_hours": 1, "created_at": _ago(7300), "resolve_at": _ago(3700 - i),
            "status": "expired", "outcome": "expired", "retirement_reason": reason,
        }

    rows = [row(i, "horizon_too_old_for_history") for i in range(2)] + [row(2, "missing_price_at_horizon")]
    predictions_store.save_predictions({"predictions": [], "resolved": rows, "stats": {}}, path=resolver.PREDICTIONS_PATH)
    tried = []
    monkeypatch.setattr(resolver, "hydrate_candles_for_netuid", lambda n, **_k: tried.append(n))
    assert resolver.regrade_expired_predictions(limit=1)["attempted"] == 1
    assert tried == [7]


def test_a_saved_candle_is_not_a_price_as_of_now(isolate_data_paths):
    candles = [{"timestamp": _ago(3600), "close": 7.0}]
    with open(resolver.PRICE_CACHE_PATH, "w") as handle:
        json.dump({"1": {"source": "taomarketcap", "candles": candles}}, handle)
    assert resolver.fetch_prices([]) == {}


def test_judges_cache_file_and_swr_reject_stale_entries(monkeypatch, tmp_path):
    jc = tmp_path / "judges_cache.json"
    jc.write_text(
        json.dumps(
            {
                "at": time.time() - 7200,
                "payload": {"judges": [{"netuid": 1, "consensus": {"verdict": "long"}}]},
            }
        )
    )
    monkeypatch.setattr(council_routes, "_JUDGES_CACHE_PATH", str(jc))
    assert council_routes._load_judges_cache_file() is None

    stale_mem = {"payload": {"judges": [{"netuid": 1}]}, "at": time.time() - 7200}
    monkeypatch.setattr(council_routes, "_kick_background_refresh", lambda *a, **k: None)
    fallback = {"judges": [], "meta": {"source": "busy"}}
    got = council_routes._cached_or_build(
        stale_mem, council_routes._JUDGES_LOCK, 60.0, lambda: {}, busy_fallback=fallback
    )
    assert got == fallback


def test_pump_overlay_ignores_stale_ladder_state():
    row = {"phase": "PUMPING", "composite_score": 0.95}
    fresh = {"subnets": {"1": {**row, "updated_at": _ago(1500)}}}
    assert pump_overlay.pump_ladder_entry(1, fresh)
    old = {"subnets": {"1": {**row, "updated_at": _ago(7200)}}}
    blended, meta = pump_overlay.apply_pump_score_overlay(
        50.0, {"netuid": 1}, pump_ladder_state=old, alpha=0.15
    )
    assert blended == 50.0
    assert meta is None


def test_tmc_overlay_preserves_live_chain_price():
    overlaid = taomarketcap._overlay_market_fields(
        [{"netuid": 1, "price": 5.0, "live": True, "source": "blockmachine"}],
        [{"netuid": 1, "price": 9.0, "volume": 1000.0, "price_change_24h": 4.2}],
    )
    assert overlaid[0]["price"] == 5.0
    assert overlaid[0]["volume"] == 1000.0
    assert overlaid[0]["price_change_24h"] == 4.2


def test_a_rating_loaded_from_the_volume_expires_with_its_saved_age(monkeypatch, tmp_path):
    saved_at = time.time() - 1790
    jc = tmp_path / "judges_cache.json"
    jc.write_text(json.dumps({"at": saved_at, "payload": {"judges": [{"netuid": 1}]}}))
    monkeypatch.setattr(council_routes, "_JUDGES_CACHE_PATH", str(jc))
    monkeypatch.setattr(council_routes, "_JUDGES_CACHE", {"at": 0.0, "payload": None})
    monkeypatch.setattr(council_routes, "_kick_background_refresh", lambda *a, **k: None)
    clock = {"now": time.time()}
    fake_time = type("FakeClock", (), {"time": staticmethod(lambda: clock["now"])})
    monkeypatch.setattr(council_routes, "time", fake_time)
    monkeypatch.setattr(freshness, "time", fake_time)
    fallback = {"judges": [], "meta": {"source": "busy"}}

    def read():
        return council_routes._cached_or_build(
            council_routes._JUDGES_CACHE, council_routes._JUDGES_LOCK, 60.0, lambda: {}, busy_fallback=fallback
        )

    assert read()["judges"] == [{"netuid": 1}]
    clock["now"] += 20
    assert read() == fallback


def test_the_resolver_skips_rows_marked_stale_or_not_live():
    rows = [
        {"netuid": 1, "price": 5.0, "stale": True},
        {"netuid": 2, "price": 4.0, "live": False},
        {"netuid": 3, "price": 9.0, "live": True},
        {"netuid": 4, "price": 7.0},
    ]
    assert resolver.fetch_prices(rows) == {3: 9.0, 4: 7.0}


@pytest.mark.parametrize("synced_at", [_ago(7200), None], ids=["old sync", "no cache file"])
def test_a_registry_fallback_row_carries_no_price(chain_cache, monkeypatch, synced_at):
    if synced_at:
        chain_cache(synced_at)
    registry = [{"netuid": 1, "name": "one", "price": 12.34}]
    monkeypatch.setattr(live_subnets, "_registry_list", lambda: registry)
    rows = live_subnets.get_live_subnets()
    assert rows == [{"netuid": 1, "name": "one"}]
    assert resolver.fetch_prices(rows) == {}
    assert registry[0]["price"] == 12.34


@pytest.mark.parametrize("age, served", [(86400, False), (60, True)], ids=["day old", "recent"])
@pytest.mark.parametrize("name", ["council", "judges"])
def test_a_timed_out_handler_serves_only_a_fresh_saved_payload(monkeypatch, name, age, served):
    saved = {"judges": [{"netuid": 99}]}
    monkeypatch.setattr(council_routes, f"_{name.upper()}_CACHE", {"at": time.time() - age, "payload": saved})
    monkeypatch.setattr(council_routes, f"_api_{name}_sync", lambda: time.sleep(0.3))
    monkeypatch.setattr(council_routes, "JUDGES_HANDLER_TIMEOUT", 0.01)
    got = asyncio.run(getattr(council_routes, f"api_{name}")())
    assert (got == saved) is served
    if not served:
        assert got["judges"] == []


def test_a_payload_stamped_in_the_future_is_not_served(monkeypatch):
    monkeypatch.setattr(council_routes, "_kick_background_refresh", lambda *a, **k: None)
    cache = {"at": time.time() + 3600, "payload": {"judges": [{"netuid": 1}]}}
    fallback = {"judges": [], "meta": {"source": "busy"}}
    got = council_routes._cached_or_build(
        cache, council_routes._COUNCIL_LOCK, 60.0, lambda: {}, busy_fallback=fallback
    )
    assert got == fallback


@pytest.mark.parametrize("stamp", [{}, {"updated_at": ""}], ids=["undated", "empty"])
def test_an_undated_ladder_entry_does_not_move_the_score(stamp):
    state = {"subnets": {"1": {"phase": "PUMPING", "composite_score": 0.95, **stamp}}}
    assert pump_overlay.apply_pump_score_overlay(50.0, {"netuid": 1}, pump_ladder_state=state, alpha=0.15) == (50.0, None)


@pytest.mark.parametrize("tmc_rows", [[], [{"netuid": 2, "price": 9.0, "volume": 1000.0}]], ids=["no tmc", "tmc priced"])
def test_a_partial_sync_does_not_carry_an_old_price_for_a_missed_netuid(monkeypatch, tmp_path, tmc_rows):
    from unittest.mock import patch

    from fetchers import taomarketcap
    from internal.bots import market_desk
    from internal.learning import ledger_heal

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    registry = [{"netuid": 1, "name": "one"}, {"netuid": 2, "name": "two", "price": 12.34}]
    monkeypatch.setattr(live_subnets, "_registry_list", lambda: registry)
    partial = {
        "rows": [{"netuid": 1, "price": 1.0}],
        "requested_netuids": [1, 2],
        "completed_netuids": [1],
        "missing_netuids": [2],
        "refresh_complete": False,
        "degraded_reason": "fetch_errors",
        "batch_expired": False,
        "netuid_outcomes": {1: "ok", 2: "rpc_error"},
    }
    with (
        patch.object(live_subnets, "registry_ready", return_value=True),
        patch.object(live_subnets, "_fetch_chain_data", return_value=partial),
    ):
        live_subnets._sync_once()

    rows = live_subnets.get_live_subnets()
    missed = next(r for r in rows if r["netuid"] == 2)
    assert missed["live"] is False
    assert "price" not in missed
    assert ledger_heal._subnet_row_for_heal({}, 2) is None
    assert market_desk._read_live_cache(2, {})["subnet"] is None
    assert resolver.fetch_prices(rows) == {1: 1.0}

    monkeypatch.setattr(taomarketcap, "_get_all_subnets_tao", lambda: tmc_rows)
    all_rows = taomarketcap.get_all_subnets()
    assert all(r.get("price") != 12.34 for r in all_rows)
    assert 2 not in resolver.fetch_prices(all_rows)


def test_a_subnet_with_no_price_is_not_graded_and_a_priced_subnet_still_is(monkeypatch, tmp_path):
    import sqlite3

    from fetchers import taomarketcap as tmc
    from message_intel import price_tracker
    from message_intel.models import Database

    tmc_rows = [
        {"netuid": 2, "name": "two"},
        {"netuid": 3, "name": "three", "price": 0.10},
    ]
    monkeypatch.setattr(tmc, "_get_all_subnets_tao", lambda: tmc_rows)
    monkeypatch.setattr(live_subnets, "_cache_path", lambda: str(tmp_path / "no_live_cache.json"))
    monkeypatch.setattr(live_subnets, "_registry_list", lambda: [])
    monkeypatch.setattr(price_tracker, "_SUBNET_PRICE_CACHE", {})
    monkeypatch.setattr(price_tracker, "_ALL_SUBNET_PRICE_CACHE", {"data": None, "cached_at": 0})

    db = Database(str(tmp_path / "message_intel.db"))
    msg_ids = {}
    for netuid in (2, 3):
        msg_id, _ = db.save_message({"source": "telegram", "content": f"SN{netuid} to the moon", "timestamp": _ago(7300)})
        db.save_price_snapshot(msg_id, 0.05, netuid=netuid)
        msg_ids[netuid] = msg_id
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE price_snapshots SET snapshot_timestamp = ?", (_ago(7200),))
    conn.commit()
    conn.close()

    price_tracker.PriceTracker(db=db).check_outcomes()

    conn = sqlite3.connect(db.db_path)
    graded = dict(conn.execute("SELECT message_id, price_1h FROM price_outcomes").fetchall())
    conn.close()
    assert msg_ids[2] not in graded, f"netuid 2 has no price but was graded at {graded.get(msg_ids[2])}"
    assert graded.get(msg_ids[3]) == 0.10


def _ingest_then_grade_on_a_tao_drop(monkeypatch, tmp_path, netuids):
    import sqlite3
    from types import SimpleNamespace

    from internal.message_intel import engine
    from message_intel import price_tracker
    from message_intel.models import Database

    cache = tmp_path / "live_subnets.json"
    cache.write_text(json.dumps({"synced_at": _ago(5 * 3600), "count": 1, "subnets": [{"netuid": 7, "price": 0.05, "live": True}]}))
    monkeypatch.setattr(live_subnets, "_cache_path", lambda: str(cache))
    monkeypatch.setattr(live_subnets, "_registry_list", lambda: [])
    monkeypatch.setattr(taomarketcap, "_get_all_subnets_tao", lambda: [])
    monkeypatch.setattr("internal.subnets.feed.get_council_subnet_feed", lambda *a, **k: ([], "none"))
    monkeypatch.setattr(price_tracker, "_SUBNET_PRICE_CACHE", {})
    monkeypatch.setattr(price_tracker, "_ALL_SUBNET_PRICE_CACHE", {"data": None, "cached_at": 0})
    monkeypatch.setattr(price_tracker, "BASELINE_FILE", str(tmp_path / "price_baselines.json"))

    db = Database(str(tmp_path / "message_intel.db"))
    monkeypatch.setattr(engine, "get_db", lambda: db)
    tao = {"price": 100.0}
    monkeypatch.setattr(price_tracker, "fetch_tao_usd", lambda: tao["price"])
    monkeypatch.setattr(engine, "_load_pipeline", lambda: (SimpleNamespace(analyze=lambda _c: {}), price_tracker.PriceTracker()))
    monkeypatch.setattr("internal.message_intel.soul_sync._extract_netuids", lambda _a: netuids)
    monkeypatch.setattr("internal.message_intel.jury.evaluate_message", lambda *_a, **_k: {"verdict": "bullish", "predicted_direction": "up", "conviction": 0.9})
    monkeypatch.setattr(engine, "apply_batch_to_soul_map", lambda **_k: {})
    monkeypatch.setattr("internal.message_intel.signals_bridge.emit_social_alert_if_needed", lambda *_a, **_k: None)

    result = engine.ingest_message({"source": "telegram", "content": "SN7 about to pump", "timestamp": _ago(7300)})
    message_id = result["message_id"]
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE price_snapshots SET snapshot_timestamp = ? WHERE message_id = ?", (_ago(7200), message_id))
    conn.commit()
    conn.close()

    tao["price"] = 90.0
    price_tracker.PriceTracker(db=db).check_outcomes()
    return message_id, [o for o in db.list_price_outcomes() if o["message_id"] == message_id]


def test_a_message_on_a_subnet_with_no_price_is_never_graded_on_tao(monkeypatch, tmp_path):
    _, outcomes = _ingest_then_grade_on_a_tao_drop(monkeypatch, tmp_path, [7])
    assert outcomes == []


def test_a_message_with_no_netuid_is_still_graded_on_tao(monkeypatch, tmp_path):
    _, outcomes = _ingest_then_grade_on_a_tao_drop(monkeypatch, tmp_path, [])
    assert len(outcomes) == 1
    assert outcomes[0]["outcome_1h"] == "dump"


@pytest.mark.parametrize("text", ["SN7", "SN #7", "SN#7", "subnet 7", "Subnet #7", "taostats.io/subnet/7"])
def test_every_spelling_of_a_subnet_is_read_as_that_subnet(text):
    from internal.message_intel.soul_sync import _extract_netuids
    from message_intel.nlp_engine import NLPAnalyzer

    assert _extract_netuids(NLPAnalyzer().analyze(f"{text} to the moon")) == [7]


def test_a_per_subnet_amount_is_not_read_as_a_subnet_number():
    from internal.message_intel.soul_sync import _extract_netuids
    from message_intel.nlp_engine import NLPAnalyzer

    assert _extract_netuids(NLPAnalyzer().analyze("emission per subnet: 2 TAO")) == []


@pytest.mark.parametrize(
    "status, price, source",
    [("ok", None, "taomarketcap"), ("ok", 0.5, "registry"), ("emergency_registry", 0.5, "taomarketcap")],
)
def test_a_subnet_with_no_live_price_gets_no_snapshot(monkeypatch, status, price, source):
    from types import SimpleNamespace

    from message_intel import price_tracker

    saved = []
    db = SimpleNamespace(save_price_snapshot=lambda *args, **_kw: saved.append(args))
    rows = ({"netuid": 7, "price": price, "source": source},)
    monkeypatch.setattr(
        subnet_universe, "get_snapshot",
        lambda: SimpleNamespace(status=status, degraded=False, rows=rows),
    )
    monkeypatch.setattr(taomarketcap, "get_all_subnets", lambda: [])
    monkeypatch.setattr(taomarketcap, "get_subnet_data", lambda _n: None)
    monkeypatch.setattr(price_tracker, "_SUBNET_PRICE_CACHE", {})
    monkeypatch.setattr(price_tracker, "_ALL_SUBNET_PRICE_CACHE", {"data": None, "cached_at": 0})

    assert price_tracker.PriceTracker(db=db).snapshot_subnet(1, 7) is None
    assert saved == []
