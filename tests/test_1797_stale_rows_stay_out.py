"""#1797: carried, chain-only and expired-cache rows never count as live."""

import dataclasses
import json
import os

import fetchers.merged_data as merged_data
import internal.subnet_universe as universe
import pytest
import server
from internal.council.snapshot_coverage import membership_scoring_candidate_rows
from internal.pump import taostats_overlay
from internal.subnets.feed import load_subnets_for_display, subnet_feed_meta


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


def test_an_expired_tmc_cache_is_an_incomplete_read(expired_tmc_cache):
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


def test_stale_rows_are_not_labelled_as_live_taomarketcap():
    assert subnet_feed_meta([_stale(1), _stale(2)])["source"] == "stale_cache"


@pytest.mark.parametrize("live", [[], [_row(2), _row(3)]], ids=["full outage", "one subnet missing"])
def test_a_carried_price_is_shown_but_never_scored_or_explained(monkeypatch, live):
    from internal.analytics.report import build_subnet_report
    from internal.council import rotation_tracker
    from internal.simivision.weighing_room import _judge_long_rows
    from internal.subnets import feed

    old = _stale(1, price=0.99, volume=900000.0, emission=5.0, apy=40.0, price_change_24h=50.0, price_change_7d=60.0)
    snap = universe.UniverseSnapshot(netuids=(1, 2, 3), rows=(old, *live), resolved_at="2026-12-31T00:00:00+00:00",
                                     status="ok" if live else "degraded", degraded=not live)
    monkeypatch.setattr(universe, "get_snapshot", lambda: snap)
    monkeypatch.setattr("internal.judges.council_routes._load_judges_cache_file", lambda: None)
    assert [r["price"] for r in feed.load_subnets_source() if r["netuid"] == 1] == [0.99]
    rows = feed.load_pick_subnets()
    assert [r["netuid"] for r in rows] == [r["netuid"] for r in live]
    assert 1 not in [r["netuid"] for r in server._registry_shell_subnets()]
    assert 1 not in [r["netuid"] for r in _judge_long_rows(server._get_subnets_hydrate()[0])]
    assert 1 not in [n for p in rotation_tracker.get_rotation_summary(rows)["patterns"] for n in p["netuids"]]
    assert server.api_pick_explain(1)["status"] == "not_found"
    assert build_subnet_report(1)["status"] == "empty"


@pytest.mark.parametrize("origin", [None, "not a date"])
def test_a_carried_row_without_a_readable_start_time_is_dropped(origin):
    rows = universe._build_rows([2], {}, prior_rows={2: _stale(2)}, prior_resolved_at=origin, prior_status="ok")
    assert rows[0]["source"] != "stale_cache"


def test_a_failed_first_read_is_tried_again(monkeypatch, tmp_path):
    path = str(tmp_path / "u.json")
    written = _write(path, [1, 2])
    with monkeypatch.context() as broken:
        broken.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(OSError("EIO")))
        provider = universe.SubnetUniverseProvider(persist_file=path)
    monkeypatch.setattr(universe, "is_universe_refresh_writer", lambda: False)
    assert provider.get_snapshot().netuids == written.netuids


def _refuse_refresh(monkeypatch, tmp_path, prior, reason):
    """One real refresh_once() that is refused, so the provider keeps the prior snapshot."""
    provider = universe.SubnetUniverseProvider(persist_file=str(tmp_path / "u.json"))
    provider.replace_snapshot_for_tests(prior)
    if reason == "nothing answered":
        provider.set_builder(universe.SnapshotBuilder(
            tmc_fetch=lambda: (set(), {}, False), probe_fetch=lambda netuids, deadline: ({}, False)))
    else:
        provider.set_builder(universe.SnapshotBuilder(tmc_fetch=_tmc({1: _row(1)}), probe_fetch=_probe))
        monkeypatch.setattr(universe, "_shrink_allowed", lambda prior, build: False)
    monkeypatch.setattr(universe, "_provider", provider)
    return provider.refresh_once()


@pytest.mark.parametrize("reason", ["nothing answered", "unsafe shrink"])
def test_a_refused_refresh_keeps_prices_for_display_only(monkeypatch, tmp_path, reason):
    prior = dataclasses.replace(_build([1, 2]), validity_map={})
    held = _refuse_refresh(monkeypatch, tmp_path, prior, reason)

    assert "retained" in held.message
    by_netuid = {r["netuid"]: r for r in held.rows}
    assert (by_netuid[1]["price"], by_netuid[1]["stale"], by_netuid[1]["source"]) == (1.0, True, "stale_cache")
    assert not {1, 2} & {r["netuid"] for r in load_subnets_for_display()}
    assert not {1, 2} & {r["netuid"] for r in taostats_overlay.load_subnets_for_pump_signals()}
    assert _refuse_refresh(monkeypatch, tmp_path, held, reason).rows == held.rows


def test_a_held_price_expires_like_any_carried_price(monkeypatch, tmp_path):
    old = dataclasses.replace(_build([1]), validity_map={}, resolved_at="2020-01-01T00:00:00+00:00")
    held = _refuse_refresh(monkeypatch, tmp_path, old, "nothing answered")
    assert not any(r.get("price") for r in held.rows)
