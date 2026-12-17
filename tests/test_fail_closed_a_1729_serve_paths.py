"""#1729 tests 13-16: every serve path refuses to present an ungated pick as a LONG."""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

import server as srv
from tests.fail_closed_testutil import (
    LIVE_SOURCE,
    SUBNETS,
    hold_row,
    install_daily_picks,
    is_long,
    live_feed_kwargs,
    published_row,
    stub_hourly_scoring,
    stub_ok_council_publish_feed,
    today,
    valid_pick,
)


@pytest.fixture(autouse=True)
def _ok_council_publish_feed(monkeypatch):
    stub_ok_council_publish_feed(monkeypatch)


def _unapproved_pick():
    return valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0})


def _directionless_pick():
    return valid_pick(signal_impact={})


def _priceless_pick():
    return valid_pick(prediction={"statement": "x"})


BAD_LONG_ROWS = [
    pytest.param(lambda: published_row(_unapproved_pick()), id="unapproved"),
    pytest.param(lambda: published_row(_directionless_pick()), id="no-direction"),
    pytest.param(lambda: published_row(_priceless_pick()), id="no-price"),
    pytest.param(lambda: published_row(valid_pick(), feed_source="registry"), id="registry-feed"),
]


# ---- 14: /api/top-pick/day --------------------------------------------------------

@pytest.fixture
def top_pick_day(tmp_path, monkeypatch):
    fallback = [{"netuid": 5, "name": "Five", "symbol": "SN5", "emission": 1.0}]
    monkeypatch.setattr(srv, "_get_subnets_with_source", lambda *a, **k: (fallback, "test"))
    monkeypatch.setattr(srv, "_get_subnets_hydrate", lambda *a, **k: (fallback, "test"))

    def get(rows):
        install_daily_picks(tmp_path, monkeypatch, rows)
        resp = TestClient(srv.app).get("/api/top-pick/day")
        assert resp.status_code == 200
        return resp.json()["picks"]

    return get


def test_top_pick_day_never_serves_hold_leftover_pick_as_long(top_pick_day):
    picks = top_pick_day([hold_row(pick=valid_pick())])
    assert not [p for p in picks if is_long(p)]


def _leftover_unapproved_row(action):
    pick = valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0})
    row = hold_row(pick=pick, feed_source=LIVE_SOURCE)
    row["date"] = today()
    row["action"] = action
    return row


@pytest.mark.parametrize(
    "action",
    [
        pytest.param(None, id="action-missing"),
        pytest.param("", id="action-empty"),
        pytest.param("SHORT", id="action-short"),
        pytest.param("unknown", id="action-unknown"),
    ],
)
def test_top_pick_day_never_serves_non_long_action_leftover_pick(action, top_pick_day):
    picks = top_pick_day([_leftover_unapproved_row(action)])
    assert not [p for p in picks if is_long(p)]


def test_top_pick_day_never_serves_hold_candidate_as_long(top_pick_day):
    candidate = valid_pick(final_confidence=0.30, confidence=0.30, action="long")
    picks = top_pick_day([hold_row(candidate=candidate)])
    assert not [p for p in picks if is_long(p)]
    assert all(p.get("subnet", {}).get("netuid") != 7 for p in picks)


@pytest.mark.parametrize("make_row", BAD_LONG_ROWS)
def test_top_pick_day_never_serves_ungated_long(make_row, top_pick_day):
    picks = top_pick_day([make_row()])
    assert not [p for p in picks if is_long(p)]


def test_top_pick_day_serves_valid_published_pick(top_pick_day):
    picks = top_pick_day([published_row(feed_source=LIVE_SOURCE)])
    assert [p["subnet"]["netuid"] for p in picks] == [7]


# ---- 14: _ordered_hour_picks ------------------------------------------------------

def test_ordered_hour_picks_no_unaudited_long(monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    subnets = [
        {"netuid": n, "name": f"S{n}", "symbol": f"S{n}", "price": 1.0 + n, "volume": 9000, "emission": float(n)}
        for n in (1, 2, 3, 4)
    ]

    def fake_score_universe(rows, ctx, *, score_hour, score_day):
        hour = [
            {
                "subnet": sn,
                "score": {
                    "total_score": 70.0 - sn["netuid"],
                    "confidence": 0.9,
                    "expert_contributions": {},
                    "scenario_tags": {},
                },
            }
            for sn in rows
        ]
        return hour, []

    monkeypatch.setattr("internal.council.score_cache.score_universe", fake_score_universe)
    monkeypatch.setattr(srv, "_record_pick_in_learning_loop", lambda *a, **k: None)
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction", lambda *a, **k: None
    )

    picks = srv._ordered_hour_picks(
        subnets, {}, limit=3, **live_feed_kwargs(srv._ordered_hour_picks)
    )
    assert picks
    ungated = [
        p["netuid"]
        for p in picks
        if str(p.get("action", "")).lower() == "long"
        and (p.get("audit") or {}).get("approved") is not True
    ]
    assert ungated == []


# ---- 14: cached daily row readers ---------------------------------------------------

def _read_hydrate():
    return srv._hydrate_daily_pick_lite({})


def _read_shell():
    return srv._read_shell_daily_pick()


def _read_mindmap():
    from internal.learning.routes import _load_today_pick_payload_lite

    return _load_today_pick_payload_lite()


def _read_dashboard():
    from internal.learning.dashboard_context import _pick_sections

    sections = _pick_sections([], {})
    daily = sections["daily_pick"]
    return {"action": daily.get("action"), "pick": sections["day_picks"]}


READERS = [
    pytest.param(_read_hydrate, id="api-daily-pick-lite"),
    pytest.param(_read_shell, id="ssr-shell"),
    pytest.param(_read_mindmap, id="mindmap-story"),
    pytest.param(_read_dashboard, id="dashboard-sections"),
]


@pytest.fixture(autouse=False)
def isolated_readers(monkeypatch):
    monkeypatch.setattr(srv, "_enrich_daily_pick_payload_lite", lambda p: dict(p))
    monkeypatch.setattr(srv, "_ordered_hour_picks", lambda *a, **k: [])


@pytest.mark.parametrize("make_row", BAD_LONG_ROWS)
def test_api_daily_pick_coerces_bad_cached_long_to_hold(make_row, tmp_path, monkeypatch, isolated_readers):
    install_daily_picks(tmp_path, monkeypatch, [make_row()])
    out = srv._hydrate_daily_pick_lite({})
    assert not is_long(out)
    assert str(out.get("action", "")).upper() == "HOLD"


@pytest.mark.parametrize("read", READERS)
@pytest.mark.parametrize("make_row", BAD_LONG_ROWS)
def test_every_daily_pick_reader_coerces_bad_cached_long_to_hold(
    read, make_row, tmp_path, monkeypatch, isolated_readers
):
    install_daily_picks(tmp_path, monkeypatch, [make_row()])
    assert not is_long(read())


@pytest.mark.parametrize("read", READERS)
def test_every_daily_pick_reader_still_serves_valid_legacy_long(
    read, tmp_path, monkeypatch, isolated_readers
):
    install_daily_picks(tmp_path, monkeypatch, [published_row()])
    assert is_long(read())


@pytest.mark.parametrize("read", READERS)
def test_every_daily_pick_reader_holds_long_without_feed_source(
    read, tmp_path, monkeypatch, isolated_readers
):
    install_daily_picks(tmp_path, monkeypatch, [published_row(feed_source=None)])
    assert not is_long(read())


# ---- 13: spotlight ------------------------------------------------------------------

def _spotlight(monkeypatch, expert):
    from internal.learning.dpick_spotlight import attach_hero_spotlight_candidate

    monkeypatch.setattr(
        "internal.simivision.weighing_room.build_weighing_candidates_from_shortlist",
        lambda subnets, daily_pick, market_context: (
            [{"netuid": 25, "name": "Mainframe", "conviction": 89, "judge_long": True}],
            10,
        ),
    )
    payload = {"action": "HOLD", "pick": None, "candidate": expert, "reason": "held"}
    return attach_hero_spotlight_candidate(payload, [{"netuid": 25, "name": "Mainframe"}])


@pytest.mark.parametrize(
    "impact",
    [
        pytest.param(None, id="no-signal-impact"),
        pytest.param({}, id="empty"),
        pytest.param({"net_direction": "neutral", "net_predicted_pct": 0.5}, id="neutral"),
        pytest.param({"net_direction": "bullish"}, id="bullish-without-pct"),
    ],
)
def test_dpick_spotlight_missing_direction_hold_is_not_bearish_conflict(impact, monkeypatch):
    expert = {"subnet": {"netuid": 13, "name": "Data Universe"}, "final_confidence": 0.58}
    if impact is not None:
        expert["signal_impact"] = impact
    out = _spotlight(monkeypatch, expert)
    assert out["candidate"]["subnet"]["netuid"] == 13
    assert "hero_spotlight_source" not in out


@pytest.mark.parametrize(
    "impact",
    [
        pytest.param({"net_direction": "bearish", "net_predicted_pct": 0.5}, id="bearish-direction"),
        pytest.param({"net_predicted_pct": -0.4}, id="negative-pct-only"),
    ],
)
def test_dpick_spotlight_bearish_hold_is_still_a_conflict(impact, monkeypatch):
    expert = {
        "subnet": {"netuid": 13, "name": "Data Universe"},
        "final_confidence": 0.58,
        "signal_impact": impact,
    }
    out = _spotlight(monkeypatch, expert)
    assert out["hero_spotlight_source"] == "judge_long"
    assert out["candidate"]["subnet"]["netuid"] == 25


# ---- 15: cockpit picks snapshot -----------------------------------------------------

@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    from internal.cockpit import picks_snapshot
    from internal.council.hourly_pick import _PICK_CACHE, clear_hourly_pick_cache

    clear_hourly_pick_cache()
    monkeypatch.setattr(
        picks_snapshot, "_registry_subnets_for_hour", lambda: [dict(s) for s in SUBNETS]
    )
    yield picks_snapshot
    _PICK_CACHE.update(key=None, ts=0.0, payload=None)


def _publishes(rows):
    return [r for r in rows if str(r.get("action", "")).lower() == "long" or r.get("audited")]


def test_picks_snapshot_never_publishes_registry_rows(snapshot, monkeypatch):
    monkeypatch.setattr(
        "internal.subnets.feed.get_council_subnet_feed",
        lambda timeout=None: ([], "none"),
    )
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    assert _publishes(snapshot._load_hour_picks()) == []


def test_picks_snapshot_does_not_mark_unapproved_cached_pick_audited(snapshot):
    from internal.council.hourly_pick import _PICK_CACHE

    cached = valid_pick(audit={"approved": False, "concerns": ["x"]}, final_confidence=0.9)
    cached["generated_at"] = "2099-01-01T00:00:00Z"
    _PICK_CACHE.update(key="k", ts=time.time(), payload=cached)
    assert [r for r in snapshot._load_hour_picks() if r.get("audited")] == []


@pytest.mark.parametrize("make_row", BAD_LONG_ROWS)
def test_picks_snapshot_day_respects_gate(make_row, snapshot, tmp_path, monkeypatch):
    install_daily_picks(tmp_path, monkeypatch, [make_row()])
    day = snapshot._load_day_snapshot()
    assert day["published"] is False
    assert not day["pick"]


def test_picks_snapshot_day_publishes_valid_legacy_row(snapshot, tmp_path, monkeypatch):
    install_daily_picks(tmp_path, monkeypatch, [published_row()])
    day = snapshot._load_day_snapshot()
    assert day["published"] is True
    assert day["pick"]["subnet"]["netuid"] == 7


# ---- 16: conviction alerts ----------------------------------------------------------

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


def test_conviction_alert_skips_hold_day_candidate(conviction):
    candidate = valid_pick(final_confidence=0.95, confidence=0.95, action="long")
    result = conviction([hold_row(candidate=candidate)])
    assert result["created_count"] == 0
    assert result["candidates"] == 0


@pytest.mark.parametrize(
    "action",
    [pytest.param(None, id="missing"), pytest.param("", id="empty"), pytest.param("SHORT", id="short")],
)
def test_conviction_skips_non_long_action_leftover_pick(action, conviction):
    pick = valid_pick(
        audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0},
        final_confidence=0.85,
        confidence=0.85,
    )
    row = hold_row(pick=pick)
    row["action"] = action
    result = conviction([row])
    assert result["created_count"] == 0
    assert result["candidates"] == 0


def test_conviction_alert_still_fires_for_published_pick(conviction):
    result = conviction([published_row(valid_pick(final_confidence=0.95, confidence=0.95))])
    assert result["created_count"] == 1


# ---- 17: stored today LONG with no feed_source is not live --------------------------

def _no_feed_long_row():
    return published_row(feed_source=None)


def test_today_long_without_feed_source_reads_as_hold(tmp_path, monkeypatch):
    from internal.council.daily_pick_engine import get_today_pick_readonly, is_servable_today_pick

    path = install_daily_picks(tmp_path, monkeypatch, [_no_feed_long_row()])
    before = path.read_bytes()
    out = get_today_pick_readonly()
    assert not is_long(out)
    assert str(out["action"]).upper() == "HOLD"
    assert is_servable_today_pick(_no_feed_long_row()) is False
    assert path.read_bytes() == before


def test_conviction_alert_skips_today_long_without_feed_source(conviction):
    result = conviction(
        [published_row(valid_pick(final_confidence=0.95, confidence=0.95), feed_source=None)]
    )
    assert result["created_count"] == 0
    assert result["candidates"] == 0


def test_letter_does_not_present_today_long_without_feed_source(tmp_path):
    from internal.letter.generator import build_weekly_letter

    path = tmp_path / "daily_picks.json"
    path.write_text(json.dumps([_no_feed_long_row()]), encoding="utf-8")
    top = build_weekly_letter(daily_picks_path=str(path))["top_pick"]
    assert top["available"] is False
    assert top["summary"] is None


# ---- 18: daily recap _summarize_pick and weighed shortlist use serve gates ---------

def _unservable_registry_long(*, letter_date: str = "2026-07-14"):
    return published_row(
        _unapproved_pick(),
        feed_source=LIVE_SOURCE,
        date=letter_date,
    )


def test_daily_recap_summarize_pick_unservable_long_not_published():
    from internal.letter.generator import _summarize_pick

    summary = _summarize_pick(_unservable_registry_long())
    assert summary["published"] is False
    assert str(summary["action"]).upper() == "HOLD"


def test_daily_recap_summarize_pick_servable_long_stays_published():
    from internal.letter.generator import _summarize_pick

    summary = _summarize_pick(published_row())
    assert summary["published"] is True
    assert str(summary["action"]).upper() == "LONG"


def test_daily_recap_markdown_does_not_label_unservable_long_published(tmp_path, monkeypatch):
    from internal.letter.generator import build_daily_letter

    preds = tmp_path / "predictions.json"
    preds.write_text(json.dumps({"predictions": [], "resolved": []}), encoding="utf-8")
    import internal.learning.predictions_store as ps

    monkeypatch.setattr(ps, "PREDICTIONS_PATH", str(preds))
    monkeypatch.setattr(
        "internal.council.scenario_memory.get_memory_snapshot",
        lambda: {"scenarios": []},
    )
    alerts_path = tmp_path / "alerts.json"
    alerts_path.write_text(json.dumps({"alerts": []}), encoding="utf-8")
    monkeypatch.setattr("internal.letter.generator.ALERTS_PATH", str(alerts_path))

    picks_path = tmp_path / "daily_picks.json"
    picks_path.write_text(json.dumps([_unservable_registry_long()]), encoding="utf-8")
    letter = build_daily_letter(date="2026-07-14", daily_picks_path=str(picks_path))
    assert letter["picks"][0]["published"] is False
    assert str(letter["picks"][0]["action"]).upper() == "HOLD"
    assert "hold/candidate" in letter["markdown"]


def test_weighed_shortlist_reads_gated_today_pick_not_raw_store(tmp_path, monkeypatch):
    install_daily_picks(tmp_path, monkeypatch, [_unservable_registry_long(letter_date=today())])
    seen: list[dict] = []

    def capture_shortlist(payload):
        seen.append(dict(payload))
        return [{"netuid": 1, "score": 0.5}]

    monkeypatch.setattr(srv, "_daily_pick_weighed_shortlist", capture_shortlist)

    client = TestClient(srv.app)
    resp = client.get("/api/daily-pick/weighed")
    assert resp.status_code == 200
    assert resp.json().get("shortlist")
    assert seen, "weighed builder must call shortlist with the gated payload"
    gated = seen[0]
    assert gated.get("pick") is None
    assert str(gated.get("action", "")).upper() == "HOLD"
