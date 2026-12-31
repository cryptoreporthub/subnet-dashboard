"""#1797: carried, chain-only and expired-cache rows never count as live."""

import json
import os

import fetchers.merged_data as merged_data
import fetchers.taomarketcap as tmc
import internal.subnet_universe as universe
import server
from internal.council.snapshot_coverage import membership_scoring_candidate_rows
from internal.pump import taostats_overlay
from internal.subnets.feed import subnet_feed_meta


def _row(netuid, **extra):
    row = {"netuid": netuid, "name": f"SN{netuid}", "price": 1.0, "volume": 5.0, "emission": 1.0,
           "price_change_24h": 0.1, "source": "taomarketcap", "sources": ["taomarketcap"]}
    row.update(extra)
    return row


def _stale(netuid, **extra):
    return _row(netuid, stale=True, source="stale_cache", **extra)


def _tmc(rows_by_netuid):
    return lambda: (set(rows_by_netuid), rows_by_netuid, True)


def _probe(netuids, deadline):
    return {n: True for n in netuids}, True


def _build(present, prior=None, netuids=None):
    rows = {n: _row(n) for n in present}
    builder = universe.SnapshotBuilder(tmc_fetch=_tmc(rows), probe_fetch=_probe)
    return builder.build(prior).snapshot


def test_scoring_candidates_skip_stale_feed_and_membership_rows():
    got, _ = membership_scoring_candidate_rows([1, 2, 3], [_row(1), _stale(2)], membership_rows=[_row(1), _stale(3)])
    assert [r["netuid"] for r in got] == [1]


def test_overlay_skips_stale_tmc_market_fields_on_chain_rows():
    live = [{"netuid": 1, "name": "SN1", "price": 0.02, "source": "finney"}]
    stale_tmc = [{"netuid": 1, "price": 0.99, "volume": 1000, "price_change_24h": 50, "emission": 99, "stale": True}]
    out = tmc._overlay_market_fields(live, stale_tmc)
    assert out[0]["price"] == 0.02
    assert out[0].get("volume") is None
    assert out[0].get("price_change_24h") is None
    assert out[0].get("market_live") is not True


def test_expired_sqlite_fallback_is_marked_stale_and_not_treated_as_live(tmp_path, monkeypatch):
    monkeypatch.setattr(tmc, "DB_PATH", str(tmp_path / "subnets.db"))
    tmc.init_db()
    tmc.set_cache("all_subnets", {"subnets": [_row(1)]})
    monkeypatch.setattr(tmc, "get_cached", lambda key: None)
    monkeypatch.setattr(tmc, "fetch_all_subnets_from_api", lambda: None)
    assert tmc._get_all_subnets_tao()[0]["stale"] is True
    assert universe._default_tmc_fetch() == (set(), {}, False)


def _pump(monkeypatch, universe_rows, cached, overlay_netuids=()):
    monkeypatch.setattr(universe, "get_pump_membership_rows", lambda: universe_rows)
    monkeypatch.setattr(merged_data, "_get_cached", lambda key: {"subnets": cached})
    monkeypatch.setattr(taostats_overlay, "_overlay_tmc_market_fields",
                        lambda rows: list(rows) + [_row(n) for n in overlay_netuids])
    return taostats_overlay.load_subnets_for_pump_signals()


def test_pump_overlay_cannot_bring_stale_rows_back(monkeypatch):
    assert _pump(monkeypatch, [_stale(2)], [_row(2)], overlay_netuids=(2,)) == []
    bare = {"netuid": 1, "source": "taomarketcap"}
    got = _pump(monkeypatch, [bare, _stale(2)], [bare], overlay_netuids=(2,))
    assert [r["netuid"] for r in got] == [1]


def test_pump_merge_keeps_the_chain_price(monkeypatch):
    got = _pump(monkeypatch, [_row(1, price=0.02, price_source="finney")], [_row(1, price=0.999)])
    assert got[0]["price"] == 0.02


def test_mostly_stale_snapshot_is_degraded_but_one_missing_row_is_not():
    first = _build([1, 2, 3])
    assert _build([1, 2], first).status == "ok"
    assert _build([1], first).status == "degraded"


def test_carried_rows_expire_after_48_hours_from_the_first_miss():
    old = "2026-01-01T00:00:00+00:00"
    rows = universe._build_rows([2], {}, prior_rows={2: _stale(2, carried_from_resolved_at=old)},
                                prior_resolved_at=old, prior_status="ok", probe_map={2: True})
    assert rows[0]["source"] != "stale_cache"


def test_deregistered_and_reregistered_rows_are_not_carried():
    common = dict(prior_resolved_at=universe.datetime.now(universe.timezone.utc).isoformat(), prior_status="ok")
    gone = universe._build_rows([2], {}, prior_rows={2: _row(2)}, probe_map={2: False}, **common)
    assert gone[0]["source"] != "stale_cache"
    again = universe._build_rows([2], {}, prior_rows={2: _row(2, registered_at=5)}, probe_map={2: True},
                                 chain_rows={2: {"registered_at": 9, "price": 1.0, "rpc": "finney"}}, **common)
    assert again[0]["source"] == "chain_only"


def test_registry_and_chain_only_rows_are_never_promoted_to_stale_cache():
    for source in ("registry", "chain_only"):
        rows = universe._build_rows(
            [2], {}, prior_rows={2: {"netuid": 2, "source": source}},
            prior_resolved_at=universe.datetime.now(universe.timezone.utc).isoformat(),
            prior_status="ok", probe_map={2: True})
        assert rows[0]["source"] != "stale_cache"


def _write(path, netuids):
    snap = _build(netuids)
    with open(path, "w") as handle:
        json.dump(snap.to_dict(), handle)
    return snap


def test_web_reader_picks_up_a_new_snapshot_and_skips_an_unchanged_bad_file(tmp_path, monkeypatch):
    path = str(tmp_path / "u.json")
    with open(path, "w") as handle:
        handle.write("{bad")
    provider = universe.SubnetUniverseProvider(persist_file=path)
    monkeypatch.setattr(universe, "is_universe_refresh_writer", lambda: False)
    calls = []
    real = json.load
    monkeypatch.setattr(universe.json, "load", lambda h: calls.append(1) or real(h))
    provider.get_snapshot()
    provider.get_snapshot()
    assert not calls
    monkeypatch.undo()
    written = _write(path + ".new", [1, 2])
    os.replace(path + ".new", path)
    monkeypatch.setattr(universe, "is_universe_refresh_writer", lambda: False)
    assert provider.get_snapshot().netuids == written.netuids


def test_pick_fallbacks_never_use_a_stale_row():
    assert server._highest_emission_pick([_row(1), _stale(2, emission=99)])["subnet"]["netuid"] == 1
    assert server._fallback_picks([_stale(2)]) == []
    assert server._ordered_hour_picks([_stale(2)], {}, limit=3, feed_source="registry") == []


def test_stale_rows_are_not_labelled_as_live_taomarketcap(monkeypatch):
    assert subnet_feed_meta([_stale(1), _stale(2)])["source"] == "stale_cache"
    monkeypatch.setattr("internal.subnets.feed.load_subnets_for_display", lambda timeout=4.0: [_stale(1)])
    assert server._get_subnets_hydrate()[1] == "registry-fallback"
