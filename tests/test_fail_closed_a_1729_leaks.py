"""#1729 Unit 0: one store-then-serve test per leak found in review of e1a5a1b6.

Each test states the requirement: a served LONG must pass today's publish gate.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict

import pytest
from fastapi.testclient import TestClient

import server as srv
from tests.fail_closed_testutil import (
    BAD_SOURCES,
    LIVE_SOURCE,
    SUBNETS,
    hold_row,
    install_daily_picks,
    published_row,
    stub_daily_engine,
    stub_ok_council_publish_feed,
    today,
    valid_pick,
)


@pytest.fixture(autouse=True)
def _ok_council_publish_feed(monkeypatch):
    stub_ok_council_publish_feed(monkeypatch)

LONGISH = ("LONG", "BUY")


def _is_long_action(value) -> bool:
    return str(value or "").upper() in LONGISH


def _longs(picks):
    return [p for p in picks if isinstance(p, dict) and _is_long_action(p.get("action"))]


def _row(netuid: int, price: float, volume: float = 500000.0, **extra):
    row = {
        "netuid": netuid,
        "name": f"S{netuid}",
        "symbol": f"S{netuid}",
        "price": price,
        "volume": volume,
        "emission": float(netuid),
    }
    row.update(extra)
    return row


def _score(sn, ctx):
    return {
        "total_score": 100.0 - float(sn["netuid"]),
        "confidence": 0.9,
        "expert_contributions": {},
        "scenario_tags": {},
        "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 2.0},
    }


@pytest.fixture
def hour_model(monkeypatch):
    """Deterministic scoring. The score cache, audit, gate and rank-fill stay real."""
    from internal.council import score_cache
    from internal.council.hourly_pick import clear_hourly_pick_cache

    clear_hourly_pick_cache()
    score_cache.clear_score_cache()
    monkeypatch.setattr(srv, "score_subnet_for_hour", _score)
    monkeypatch.setattr(srv, "score_subnet_for_day", _score)
    monkeypatch.setattr("internal.council.hourly_pick.score_subnet_for_hour", _score)
    monkeypatch.setattr("internal.council.hourly_pick.pick_reasons", lambda *a, **k: [])
    monkeypatch.setattr(
        "internal.council.scoring_context.enrich_scoring_market_context",
        lambda ctx=None: dict(ctx or {}),
    )
    monkeypatch.setattr(srv, "_record_pick_in_learning_loop", lambda *a, **k: None)
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction", lambda *a, **k: None
    )
    yield
    clear_hourly_pick_cache()
    score_cache.clear_score_cache()


def _good_rows():
    return [_row(n, 12.0) for n in (1, 2, 3, 4)]


# ---- 1, 2: /api/top-pick/hour cache on busy and timeout ------------------------------

@pytest.fixture
def hour_route(hour_model, monkeypatch):
    rows = _good_rows()
    feed = {"source": LIVE_SOURCE}
    monkeypatch.setattr(srv, "_get_subnets_with_source", lambda *a, **k: (rows, feed["source"]))
    monkeypatch.setattr(srv, "_get_subnets_hydrate", lambda *a, **k: (rows, "registry"))
    monkeypatch.setattr(srv, "_market_context_with_weights", lambda subnets: {})
    monkeypatch.setattr(srv, "_HOUR_PICK_CACHE", {"at": 0.0, "payload": None})
    client = TestClient(srv.app)

    def build_live_then_age():
        first = client.get("/api/top-pick/hour")
        assert first.status_code == 200
        assert _longs(first.json()["picks"]), "precondition: live build must cache a LONG"
        feed["source"] = "registry"
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + srv._HOUR_PICK_TTL + 3600)

    return client, build_live_then_age


def test_hour_pick_cache_hits_non_live_when_fingerprint_matches():
    cached = {"picks": [{"netuid": 3, "action": "HOLD"}]}
    fp = ("fp-degraded", "registry")
    srv._hour_pick_cache_put(cached, fp)
    assert srv._hour_pick_cache_get(fp) is cached


def test_weekly_letter_long_without_stored_pick_not_available(tmp_path, monkeypatch):
    from internal.letter.generator import build_weekly_letter

    row = hold_row()
    row["action"] = "long"
    row["pick"] = None
    row["candidate"] = valid_pick()
    path = install_daily_picks(tmp_path, monkeypatch, [row])
    top = build_weekly_letter(daily_picks_path=str(path))["top_pick"]
    assert not top.get("available")
    assert top.get("held")


def test_hour_pick_cache_does_not_pair_split_payload_and_fingerprint():
    srv._HOUR_PICK_CACHE.clear()
    srv._HOUR_PICK_CACHE.update(
        {
            "payload": {"picks": [{"netuid": 1, "action": "LONG"}]},
            "fingerprint": ("fp-new", LIVE_SOURCE),
            "at": time.time(),
        }
    )
    assert srv._hour_pick_cache_get(("fp-new", LIVE_SOURCE)) is None
    fresh = {"picks": [{"netuid": 2, "action": "LONG"}]}
    srv._hour_pick_cache_put(fresh, ("fp-new", LIVE_SOURCE))
    assert srv._hour_pick_cache_get(("fp-new", LIVE_SOURCE)) is fresh


def test_hour_route_busy_branch_does_not_serve_expired_cached_long(hour_route):
    client, build_live_then_age = hour_route
    build_live_then_age()
    assert srv._HOUR_PICK_LOCK.acquire(blocking=False)
    try:
        resp = client.get("/api/top-pick/hour")
    finally:
        srv._HOUR_PICK_LOCK.release()
    assert resp.status_code == 200
    picks = resp.json()["picks"]
    assert isinstance(picks, list) and picks, "route must serve the HOLD fallback, not an empty list"
    assert "action" in picks[0]
    assert _longs(picks) == []


def test_hour_route_timeout_branch_does_not_serve_expired_cached_long(hour_route, monkeypatch):
    client, build_live_then_age = hour_route
    build_live_then_age()

    async def timed_out(fn, timeout_s, *, label, executor=None):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(srv, "_to_thread_timeout", timed_out)
    resp = client.get("/api/top-pick/hour")
    assert resp.status_code == 200
    picks = resp.json()["picks"]
    assert isinstance(picks, list) and picks, "route must serve the HOLD fallback, not an empty list"
    assert "action" in picks[0]
    assert _longs(picks) == []


def test_hour_route_fresh_cache_not_served_after_live_feed_dies(hour_route, monkeypatch):
    client, _ = hour_route
    first = client.get("/api/top-pick/hour")
    assert _longs(first.json()["picks"]), "precondition: live build must cache a LONG"
    monkeypatch.setattr(srv, "_get_subnets_with_source", lambda *a, **k: (_good_rows(), "registry"))
    picks = client.get("/api/top-pick/hour").json()["picks"]
    assert _longs(picks) == []


# ---- 3: rank-fill under a rank-1 HOLD --------------------------------------------------

def test_rank_fill_adds_no_long_when_rank_one_is_hold(hour_model, monkeypatch):
    rows = _good_rows()
    control = srv._ordered_hour_picks(rows, {}, limit=3, feed_source=LIVE_SOURCE)
    assert len(_longs(control)) == 3, "precondition: fill happens under a LONG rank 1"

    hold = {
        "subnet": {"netuid": 1, "name": "S1", "symbol": "S1"},
        "score": 0.0,
        "confidence": 0.0,
        "action": "HOLD",
        "hold_kind": "model",
        "hold_reason": "confidence below gate",
    }
    monkeypatch.setattr(srv, "select_hourly_pick", lambda *a, **k: dict(hold))
    picks = srv._ordered_hour_picks(rows, {}, limit=3, feed_source=LIVE_SOURCE)
    assert str(picks[0]["action"]).upper() == "HOLD"
    assert _longs(picks[1:]) == []


# ---- 4: stale score-cache row ----------------------------------------------------------

def test_rank_fill_does_not_publish_long_from_cached_row_after_price_collapse(hour_model):
    from internal.council.hourly_pick import clear_hourly_pick_cache

    warm = srv._ordered_hour_picks(_good_rows(), {}, limit=3, feed_source=LIVE_SOURCE)
    assert len(_longs(warm)) == 3, "precondition: warm call fills ranks 2 and 3"

    clear_hourly_pick_cache()
    live = [_row(1, 12.0)] + [_row(n, 0.0, volume=0.0) for n in (2, 3, 4)]
    picks = srv._ordered_hour_picks(live, {}, limit=3, feed_source=LIVE_SOURCE)
    assert picks and picks[0]["netuid"] == 1, "rank 1 must still be served"
    assert [p["netuid"] for p in picks][0] == 1
    assert [p["netuid"] for p in _longs(picks) if p["netuid"] in (2, 3, 4)] == []


# ---- 5: worker proxy degraded /api/daily-pick -----------------------------------------

@pytest.fixture
def worker_cache(monkeypatch):
    import internal.worker_proxy as wp

    monkeypatch.setattr(wp, "_LAST_GOOD_PAYLOADS", OrderedDict())
    monkeypatch.setattr(wp, "_PAYLOAD_CACHE_SIZES", {})
    return wp


def _worker_payload(pick, date):
    return {
        "status": "ok",
        "date": date,
        "action": "long",
        "pick": pick,
        "candidate": None,
        "feed_source": LIVE_SOURCE,
    }


def test_worker_proxy_degraded_strips_hold_with_nested_unapproved_pick(worker_cache):
    row = hold_row(
        pick=valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0}),
    )
    worker_cache._store_payload_cache("/api/daily-pick", "", row)
    body = json.loads(worker_cache._proxy_degraded_response("/api/daily-pick").body)
    assert body.get("action") == "HOLD"
    assert body.get("pick") is None


@pytest.mark.parametrize(
    "pick,date",
    [
        pytest.param(valid_pick(), "2020-01-01", id="yesterday-long"),
        pytest.param(
            valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0}),
            None,
            id="unapproved-today-long",
        ),
    ],
)
def test_worker_proxy_degraded_daily_pick_never_serves_cached_ungated_long(worker_cache, pick, date):
    worker_cache._store_payload_cache("/api/daily-pick", "", _worker_payload(pick, date or today()))
    resp = worker_cache._proxy_degraded_response("/api/daily-pick")
    assert resp is not None and resp.status_code == 200
    body = json.loads(resp.body)
    assert isinstance(body, dict) and "status" in body and "date" in body
    assert not _is_long_action(body.get("action"))
    assert not body.get("pick")


# ---- 6: board fallback over a local HOLD ----------------------------------------------

def test_board_worker_cache_strips_hold_with_nested_unapproved_pick(worker_cache, monkeypatch):
    monkeypatch.setattr(srv, "_read_shell_daily_pick", lambda: {})
    row = hold_row(
        pick=valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0}),
    )
    worker_cache._store_payload_cache("/api/daily-pick", "", row)
    board = srv._today_daily_pick_for_board()
    assert board is not None
    assert board.get("action") == "HOLD"
    assert board.get("pick") is None


def test_board_fallback_does_not_resurrect_worker_long_over_local_hold(worker_cache, tmp_path, monkeypatch):
    install_daily_picks(tmp_path, monkeypatch, [hold_row()])
    worker_cache._store_payload_cache("/api/daily-pick", "", _worker_payload(valid_pick(), today()))
    board = srv._today_daily_pick_for_board()
    assert board is not None, "board must serve the local HOLD row"
    assert "status" in board and board.get("date") == today()
    assert not _is_long_action((board or {}).get("action"))
    assert not (board or {}).get("pick")


def test_board_keeps_local_unservable_today_long_over_worker_cache(
    worker_cache, tmp_path, monkeypatch
):
    install_daily_picks(tmp_path, monkeypatch, [published_row(feed_source=None)])
    worker_cache._store_payload_cache("/api/daily-pick", "", _worker_payload(valid_pick(), today()))
    board = srv._today_daily_pick_for_board()
    assert board is not None
    assert not _is_long_action((board or {}).get("action"))
    assert not (board or {}).get("pick")


# ---- 7: malformed numeric feed field --------------------------------------------------

# The scorer ranks by netuid (score = 100 - netuid): 1 -> 99, 4 -> 96, 7 -> 93, 8 -> 92.
# Netuid 4 is the first fill candidate after rank 1. Its malformed price must drop it;
# the valid control proves the drop is caused by the malformed field alone.
@pytest.mark.parametrize(
    "price_change_24h, expected",
    [
        pytest.param("N/A", [1, 7, 8], id="malformed-dropped"),
        pytest.param(None, [1, 4, 7], id="valid-control-kept"),
    ],
)
def test_rank_fill_malformed_price_change_never_yields_long(hour_model, price_change_24h, expected):
    extra = {} if price_change_24h is None else {"price_change_24h": price_change_24h}
    rows = [_row(1, 12.0), _row(4, 12.0, **extra), _row(7, 12.0), _row(8, 12.0)]
    picks = srv._ordered_hour_picks(rows, {}, limit=3, feed_source=LIVE_SOURCE)
    assert [p["netuid"] for p in picks] == expected
    assert _is_long_action(picks[0]["action"]), "precondition: rank 1 is a LONG"


# ---- 8: letter readers ----------------------------------------------------------------

def _unapproved_today_long():
    return published_row(
        valid_pick(
            audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0},
            final_confidence=0.9,
            confidence=0.9,
        )
    )


def test_brain_letter_does_not_present_unapproved_today_long(tmp_path, monkeypatch):
    from internal.letter.brain_letter import _today_pick_block

    install_daily_picks(tmp_path, monkeypatch, [_unapproved_today_long()])
    block = _today_pick_block()
    assert block is not None and {"action", "published", "date"} <= set(block)
    assert not _is_long_action(block.get("action"))
    assert block.get("published") is False


def test_weekly_letter_does_not_present_unapproved_today_long(tmp_path, monkeypatch):
    from internal.letter.generator import build_weekly_letter

    path = install_daily_picks(tmp_path, monkeypatch, [_unapproved_today_long()])
    top = build_weekly_letter(daily_picks_path=str(path))["top_pick"]
    assert top is not None and {"action", "available"} <= set(top)
    assert not _is_long_action(top.get("action"))
    assert not top.get("available")


def _hold_with_leftover_pick():
    return hold_row(
        pick=valid_pick(),
        hold_kind="model",
        reason="low confidence",
        feed_source=None,
    )


def test_weekly_letter_hold_with_leftover_pick_is_held_not_available(tmp_path, monkeypatch):
    from internal.letter.generator import build_weekly_letter

    path = install_daily_picks(tmp_path, monkeypatch, [_hold_with_leftover_pick()])
    letter = build_weekly_letter(daily_picks_path=str(path))
    top = letter["top_pick"]
    assert not _is_long_action(top.get("action"))
    assert top.get("available") is False
    assert top.get("held") is True
    assert "No published long this period" in letter["markdown"]
    assert "SN7 Seven" not in letter["markdown"]


def test_brain_letter_hold_with_leftover_pick_is_not_published(tmp_path, monkeypatch):
    from internal.letter.brain_letter import _today_pick_block

    install_daily_picks(tmp_path, monkeypatch, [_hold_with_leftover_pick()])
    block = _today_pick_block()
    assert not _is_long_action(block.get("action"))
    assert block.get("published") is False


# ---- 9: conviction alerts -------------------------------------------------------------

@pytest.fixture
def conviction(tmp_path, monkeypatch):
    from internal.conviction_alerts.evaluate import run_conviction_evaluation
    from internal.signals.alerts import AlertEngine

    alerts = tmp_path / "alerts.json"
    subs = tmp_path / "subs.json"
    alerts.write_text(json.dumps({"alerts": []}), encoding="utf-8")
    subs.write_text(json.dumps({"webhooks": []}), encoding="utf-8")
    monkeypatch.setenv("ALERTS_PATH", str(alerts))
    monkeypatch.setenv("ALERT_SUBSCRIPTIONS_PATH", str(subs))
    monkeypatch.setenv("CONVICTION_ALERTS_ENABLED", "on")
    monkeypatch.setenv("CONVICTION_ALERT_MIN", "70")
    monkeypatch.setenv("PREDICTIONS_PATH", str(tmp_path / "no_predictions.json"))
    monkeypatch.setenv("SOUL_MAP_PATH", str(tmp_path / "no_soul_map.json"))
    engine = AlertEngine(alerts_path=str(alerts), subscriptions_path=str(subs))

    def run(rows):
        install_daily_picks(tmp_path, monkeypatch, rows)
        return run_conviction_evaluation(engine)

    return run


def test_conviction_alert_skips_stored_long_that_fails_todays_gate(conviction):
    bad = valid_pick(
        audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0},
        final_confidence=0.95,
        confidence=0.95,
    )
    result = conviction([published_row(bad)])
    assert isinstance(result, dict), "evaluation must return normally"
    assert result["created_count"] == 0
    assert result["candidates"] == 0


# ---- 10: model HOLD regeneration (deferred) -------------------------------------------

@pytest.mark.xfail(strict=True, reason="deferred, #1729 follow-up")
def test_model_hold_with_candidate_is_not_regenerated_on_non_force_call(tmp_path, monkeypatch):
    import internal.council.daily_pick_engine as engine

    candidate = valid_pick(final_confidence=0.30, confidence=0.30)
    row = hold_row(candidate=candidate, hold_kind="model")
    install_daily_picks(tmp_path, monkeypatch, [row])
    calls = stub_daily_engine(monkeypatch, valid_pick(final_confidence=0.9, confidence=0.9))
    out = engine.get_or_create_today_pick(SUBNETS, {}, feed_source=LIVE_SOURCE)
    assert calls["select"] == []
    assert str(out["action"]).upper() == "HOLD"


# ---- 9: cockpit SSE snapshot reads the hourly cache ----------------------------------

def test_cockpit_snapshot_does_not_serve_expired_cached_long(hour_model, monkeypatch):
    from internal.cockpit import picks_snapshot
    from internal.council.hourly_pick import _PICK_CACHE, _PICK_CACHE_TTL

    monkeypatch.setattr(
        "internal.subnets.feed.get_council_subnet_feed",
        lambda timeout=None: ([], "none"),
    )
    monkeypatch.setitem(picks_snapshot._SNAPSHOT_CACHE, "payload", None)
    monkeypatch.setitem(picks_snapshot._SNAPSHOT_CACHE, "at", 0.0)
    monkeypatch.setattr(picks_snapshot, "_registry_subnets_for_hour", _good_rows)
    _PICK_CACHE.update(key=None, ts=time.time() - _PICK_CACHE_TTL - 3600, payload=valid_pick())
    snap = picks_snapshot.build_picks_snapshot()
    picks = snap["hour"]["picks"]
    assert isinstance(picks, list)
    assert _longs(picks) == []


# ---- 11: score cache keyed on the rows' own scoring fields --------------------------

def test_score_universe_rescoring_after_price_change_flip_matches_fresh_score(monkeypatch):
    from internal.council import score_cache

    monkeypatch.setattr(
        "internal.council.scoring_context.enrich_scoring_market_context",
        lambda ctx=None: dict(ctx or {}),
    )

    def totals(rows):
        hour, _ = score_cache.score_universe(
            rows, {}, score_hour=srv.score_subnet_for_hour, score_day=srv.score_subnet_for_day
        )
        return {i["subnet"]["netuid"]: i["score"]["total_score"] for i in hour}

    up = [_row(1, 12.0), _row(2, 12.0, price_change_24h=2.0)]
    down = [_row(1, 12.0), _row(2, 12.0, price_change_24h=-2.0)]
    score_cache.clear_score_cache()
    try:
        warm = totals(up)
        flipped = totals(down)
        score_cache.clear_score_cache()
        fresh = totals(down)
    finally:
        score_cache.clear_score_cache()
    assert warm[2] != fresh[2], "precondition: the flip must move the score"
    assert flipped[2] == fresh[2]


# ---- 12: worker cache after a successful empty daily-pick ----------------------------

def test_worker_cache_drops_long_after_successful_empty_daily_pick(worker_cache):
    worker_cache._store_payload_cache("/api/daily-pick", "", _worker_payload(valid_pick(), today()))
    assert worker_cache._cached_payload_response("/api/daily-pick") is not None, (
        "precondition: a valid same-day LONG is served from cache"
    )
    empty = {"status": "success", "date": today(), "action": "HOLD", "pick": None, "candidate": None}
    worker_cache._store_payload_cache("/api/daily-pick", "", empty)
    assert worker_cache._cached_payload_response("/api/daily-pick") is None


# ---- 14: letter reads a timestamped same-day row through the publish gate -----------

@pytest.mark.parametrize(
    "pick, published",
    [
        pytest.param(valid_pick(), True, id="passes-gate"),
        pytest.param(
            valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0}),
            False,
            id="fails-gate",
        ),
    ],
)
def test_brain_letter_timestamped_same_day_row_follows_publish_gate(tmp_path, monkeypatch, pick, published):
    from internal.letter.brain_letter import _today_pick_block

    row = published_row(pick, date=f"{today()}T00:00:00Z")
    install_daily_picks(tmp_path, monkeypatch, [row])
    block = _today_pick_block()
    assert block["published"] is published
    assert _is_long_action(block["action"]) is published


# ---- 15: hour route, fresh live LONG in cache, hydrate times out ---------------------

def test_hour_route_hydrate_timeout_does_not_serve_fresh_cached_long(hour_route, monkeypatch):
    client, _ = hour_route
    first = client.get("/api/top-pick/hour")
    assert _longs(first.json()["picks"]), "precondition: live build must cache a LONG"

    def hydrate_timeout(*a, **k):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(srv, "_get_subnets_with_source", hydrate_timeout)
    resp = client.get("/api/top-pick/hour")
    assert resp.status_code == 200
    body = resp.json()
    picks = body["picks"]
    assert isinstance(picks, list) and picks, "route must serve the HOLD fallback, not an empty list"
    assert "action" in picks[0]
    assert _longs(picks) == []
    assert body.get("status") == "timeout", "the timeout branch must be the one that answered"


# ---- 16: hour route cache must follow the live rows, not only the TTL ----------------

def _direction_scorer(sn, ctx):
    bullish = float(sn.get("price_change_24h") or 0) > 0
    return {
        "total_score": 100.0 - float(sn["netuid"]),
        "confidence": 0.9,
        "expert_contributions": {},
        "scenario_tags": {},
        "signal_impact": {
            "net_direction": "bullish" if bullish else "bearish",
            "net_predicted_pct": 2.0 if bullish else -2.0,
        },
    }


@pytest.fixture
def direction_hour_route(hour_model, monkeypatch):
    monkeypatch.setattr(srv, "score_subnet_for_hour", _direction_scorer)
    monkeypatch.setattr(srv, "score_subnet_for_day", _direction_scorer)
    monkeypatch.setattr("internal.council.hourly_pick.score_subnet_for_hour", _direction_scorer)
    live = {"change": 2.0}
    monkeypatch.setattr(
        srv,
        "_get_subnets_with_source",
        lambda *a, **k: ([_row(n, 12.0, price_change_24h=live["change"]) for n in (1, 2, 3, 4)], LIVE_SOURCE),
    )
    monkeypatch.setattr(
        srv, "_market_context_with_weights", lambda rows: {"tao_change_24h": srv._market_mood_proxy(rows)}
    )
    monkeypatch.setattr(srv, "_HOUR_PICK_CACHE", {"at": 0.0, "payload": None})
    return TestClient(srv.app), live


def test_hour_route_cache_not_served_after_live_rows_flip_bearish(direction_hour_route):
    client, live = direction_hour_route
    first = client.get("/api/top-pick/hour").json()["picks"]
    assert _longs(first), "precondition: bullish live rows publish a LONG"
    live["change"] = -2.0
    picks = client.get("/api/top-pick/hour").json()["picks"]
    assert _longs(picks) == []


def test_hour_route_cache_still_serves_when_live_rows_unchanged(direction_hour_route, monkeypatch):
    client, _ = direction_hour_route
    calls = []
    real = srv._ordered_hour_picks
    monkeypatch.setattr(srv, "_ordered_hour_picks", lambda *a, **k: calls.append(1) or real(*a, **k))
    first = client.get("/api/top-pick/hour").json()["picks"]
    second = client.get("/api/top-pick/hour").json()["picks"]
    assert _longs(first) and _longs(second)
    assert len(calls) == 1, "unchanged live rows must be served from the cache"


# ---- 17: cockpit picks follow the live rows (snapshot cache and stale-on-timeout) ----

@pytest.fixture
def cockpit_live(direction_hour_route, monkeypatch):
    from internal.cockpit import picks_snapshot

    client, live = direction_hour_route
    monkeypatch.setattr(
        "internal.subnets.feed.get_council_subnet_feed",
        lambda *a, **k: ([_row(n, 12.0, price_change_24h=live["change"]) for n in (1, 2, 3, 4)], LIVE_SOURCE),
    )
    monkeypatch.setattr(picks_snapshot, "_SNAPSHOT_CACHE", {"at": 0.0, "payload": None})
    first = client.get("/api/top-pick/hour").json()["picks"]
    assert _longs(first), "precondition: the hour route publishes a LONG on bullish live rows"
    return picks_snapshot, live


def test_cockpit_snapshot_does_not_serve_warm_long_after_live_rows_flip_bearish(cockpit_live):
    picks_snapshot, live = cockpit_live
    assert _longs(picks_snapshot.build_picks_snapshot()["hour"]["picks"]), (
        "precondition: bullish live rows show a LONG"
    )
    live["change"] = -2.0
    assert _longs(picks_snapshot.build_picks_snapshot()["hour"]["picks"]) == []


def test_cockpit_snapshot_still_serves_warm_long_while_live_rows_unchanged(cockpit_live):
    picks_snapshot, _ = cockpit_live
    first = picks_snapshot.build_picks_snapshot()["hour"]["picks"]
    second = picks_snapshot.build_picks_snapshot()["hour"]["picks"]
    assert _longs(first) and _longs(second)


def test_cockpit_stale_on_timeout_does_not_serve_long_after_live_rows_flip_bearish(cockpit_live, monkeypatch):
    from internal.cockpit import routes

    picks_snapshot, live = cockpit_live
    warm = asyncio.run(routes._build_picks_payload())
    assert _longs(warm["hour"]["picks"]), "precondition: bullish live rows show a LONG"
    live["change"] = -2.0

    def slow_build():
        time.sleep(0.4)
        return picks_snapshot.build_picks_snapshot()

    monkeypatch.setattr(routes, "build_picks_snapshot", slow_build)
    monkeypatch.setattr(routes, "_PICKS_BUILD_TIMEOUT", 0.05)
    timed_out = asyncio.run(routes._build_picks_payload())
    assert timed_out["status"] in ("stale", "timeout"), "the timeout branch must be the one that answered"
    assert _longs(timed_out["hour"]["picks"]) == []


# ---- 18: worker cache, empty daily-pick, both readers of the bare daily-pick key ------

def test_worker_cache_empty_daily_pick_removes_long_from_degraded_response_and_board(worker_cache, monkeypatch):
    monkeypatch.setattr(srv, "_read_shell_daily_pick", lambda: {})
    worker_cache._store_payload_cache("/api/daily-pick", "", _worker_payload(valid_pick(), today()))
    degraded = json.loads(worker_cache._proxy_degraded_response("/api/daily-pick").body)
    board = srv._today_daily_pick_for_board()
    assert _is_long_action(degraded.get("action")), "precondition: degraded response serves the cached LONG"
    assert board and _is_long_action(board.get("action")), "precondition: board serves the cached LONG"

    empty = {"status": "success", "date": today(), "action": "HOLD", "pick": None, "candidate": None}
    worker_cache._store_payload_cache("/api/daily-pick", "", empty)

    degraded = json.loads(worker_cache._proxy_degraded_response("/api/daily-pick").body)
    assert not _is_long_action(degraded.get("action"))
    assert not degraded.get("pick")
    board = srv._today_daily_pick_for_board()
    assert not _is_long_action((board or {}).get("action"))
    assert not (board or {}).get("pick")


# ---- 19: weekly letter says HOLD, not "no data", for a stored pick that fails the gate

def test_weekly_letter_renders_hold_for_stored_pick_failing_the_gate(tmp_path, monkeypatch):
    from internal.letter import generator

    monkeypatch.setattr(generator, "_win_rate_block", lambda: {"available": False})
    monkeypatch.setattr(generator, "_scenarios_block", lambda limit=3: [])
    path = install_daily_picks(tmp_path, monkeypatch, [_unapproved_today_long()])
    letter = generator.build_weekly_letter(daily_picks_path=str(path))
    assert "No published long this period" in letter["markdown"]
    assert "No top pick data yet" not in letter["markdown"]
    assert letter["empty"] is False
    assert not _is_long_action(letter["top_pick"].get("action"))


# ---- 20: hour route timeout branch must not read the feed on the event loop ---------

def test_hour_route_timeout_branch_reads_no_feed_on_the_event_loop(hour_route, monkeypatch):
    client, _ = hour_route
    feed_reads = []
    monkeypatch.setattr(srv, "_get_subnets_hydrate", lambda *a, **k: feed_reads.append("hydrate") or ([], "x"))
    monkeypatch.setattr(
        "internal.subnets.feed.get_council_subnet_feed", lambda *a, **k: feed_reads.append("feed") or ([], "x")
    )
    monkeypatch.setattr(
        "internal.subnets.feed.load_subnets_for_display", lambda *a, **k: feed_reads.append("display") or []
    )

    async def timed_out(fn, timeout_s, *, label, executor=None):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(srv, "_to_thread_timeout", timed_out)
    body = client.get("/api/top-pick/hour").json()
    assert body.get("status") == "timeout"
    assert isinstance(body["picks"], list) and body["picks"] and "action" in body["picks"][0]
    assert _longs(body["picks"]) == []
    assert feed_reads == []


# ---- 21: the learning ledger records only picks the hour route returned --------------

@pytest.fixture
def recorded_hour_picks(hour_route, monkeypatch):
    client, _ = hour_route
    recorded = []
    monkeypatch.setattr(srv, "_record_pick_in_learning_loop", lambda pick, *a, **k: recorded.append(pick))

    def recorded_long_netuids():
        return {r["subnet"]["netuid"] for r in recorded if _is_long_action(r.get("action"))}

    return client, recorded_long_netuids


def test_hour_route_records_the_long_it_returns(recorded_hour_picks):
    client, recorded_long_netuids = recorded_hour_picks
    served = {p["netuid"] for p in _longs(client.get("/api/top-pick/hour").json()["picks"])}
    assert served, "precondition: the route returns a LONG"
    assert recorded_long_netuids() == {1}
    assert 1 in served


def test_hour_route_records_no_long_it_did_not_return_when_rank_fill_scoring_fails(
    recorded_hour_picks, monkeypatch
):
    client, recorded_long_netuids = recorded_hour_picks

    def scorer_down(*a, **k):
        raise RuntimeError("scorer down")

    monkeypatch.setattr("internal.council.score_cache.score_universe", scorer_down)
    served = {p["netuid"] for p in _longs(client.get("/api/top-pick/hour").json()["picks"])}
    assert recorded_long_netuids() - served == set()
