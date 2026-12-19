"""#1729 tests 3, 7, 11: get_or_create_today_pick fails closed, tags the HOLD, and retries data holds."""

from __future__ import annotations

import json

import pytest

import internal.council.daily_pick_engine as engine
from tests.fail_closed_testutil import (
    BAD_SOURCES,
    LIVE_SOURCE,
    SUBNETS,
    hold_row,
    install_daily_picks,
    live_feed_kwargs,
    published_row,
    stub_daily_engine,
    valid_pick,
)

CONFIDENT = {"final_confidence": 0.9, "confidence": 0.9}


def _run(source=LIVE_SOURCE, **kwargs):
    return engine.get_or_create_today_pick(
        SUBNETS, {}, **live_feed_kwargs(engine.get_or_create_today_pick, source), **kwargs
    )


def _is_hold(out) -> bool:
    return str(out["action"]).upper() == "HOLD" and not out.get("pick")


@pytest.fixture
def store(tmp_path, monkeypatch):
    return install_daily_picks(tmp_path, monkeypatch)


def test_daily_pick_holds_when_red_team_unapproved_even_if_confidence_high(store, monkeypatch):
    pick = valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.9}, **CONFIDENT)
    calls = stub_daily_engine(monkeypatch, pick)
    out = _run()
    assert str(out["action"]).upper() == "HOLD"
    assert out["pick"] is None
    assert out.get("hold_kind") == "data"
    assert calls["pick"] == []


def test_daily_pick_unapproved_hold_is_persisted_as_hold(store, monkeypatch):
    pick = valid_pick(audit={"approved": False, "concerns": ["x"], "adjusted_confidence": 0.9}, **CONFIDENT)
    stub_daily_engine(monkeypatch, pick)
    _run()
    row = json.loads(store.read_text(encoding="utf-8"))[-1]
    assert str(row["action"]).upper() == "HOLD"
    assert row["pick"] is None


def test_daily_pick_approved_pair_publishes(store, monkeypatch):
    calls = stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    out = _run()
    assert str(out["action"]).upper() == "LONG"
    assert len(calls["pick"]) == 1


@pytest.mark.parametrize("source", BAD_SOURCES)
def test_pick_holds_on_static_fallback_registry_unknown_or_stale_feed(source, store, monkeypatch):
    calls = stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    out = _run(source)
    assert _is_hold(out)
    assert out.get("hold_kind") == "data"
    assert calls["pick"] == []


@pytest.mark.parametrize(
    "mutate, kind",
    [
        pytest.param(lambda p: p.update(audit={"approved": False}), "data", id="audit"),
        pytest.param(lambda p: p.update(prediction={"statement": "x"}), "data", id="no-price"),
        pytest.param(lambda p: p.update(prediction={"reference_price": 0.0}), "data", id="zero-price"),
        pytest.param(lambda p: p.update(signal_impact={}), "model", id="no-direction"),
        pytest.param(
            lambda p: p.update(signal_impact={"net_direction": "neutral", "net_predicted_pct": 1.0}),
            "model",
            id="neutral",
        ),
        pytest.param(
            lambda p: p.update(signal_impact={"net_direction": "bearish", "net_predicted_pct": -1.0}),
            "model",
            id="bearish",
        ),
        pytest.param(lambda p: p.update(final_confidence=0.30, confidence=0.30), "model", id="low-confidence"),
    ],
)
def test_daily_pick_hold_kind_matches_blocker(mutate, kind, store, monkeypatch):
    pick = valid_pick(**CONFIDENT)
    mutate(pick)
    stub_daily_engine(monkeypatch, pick)
    out = _run()
    assert _is_hold(out)
    assert out.get("hold_kind") == kind
    assert out.get("reason")


def test_data_hold_skips_shadow_and_retries_on_live_feed(store, monkeypatch):
    unapproved = valid_pick(audit={"approved": False}, **CONFIDENT)
    calls = stub_daily_engine(monkeypatch, unapproved)
    first = _run()
    assert _is_hold(first)
    assert first.get("hold_kind") == "data"
    assert len(calls["hold"]) == 1
    hold = calls["hold"][0]
    shadow_requested = hold.get("subnet") is not None and hold.get("record_shadow", True)
    assert not shadow_requested

    retry_calls = stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    second = _run(LIVE_SOURCE)
    assert str(second["action"]).upper() == "LONG"
    assert retry_calls["select"] == [1]


def test_model_hold_keeps_its_shadow(store, monkeypatch):
    pick = valid_pick(final_confidence=0.30, confidence=0.30)
    calls = stub_daily_engine(monkeypatch, pick)
    out = _run()
    assert _is_hold(out)
    assert len(calls["hold"]) == 1
    hold = calls["hold"][0]
    assert hold.get("subnet") is not None
    assert hold.get("record_shadow", True)


def test_today_pick_ready_false_for_data_hold_true_for_model_hold_and_long(tmp_path, monkeypatch):
    from internal.council.pick_scheduler import _today_pick_ready

    cases = [
        (hold_row(hold_kind="data"), False),
        (hold_row(hold_kind="model"), True),
        (published_row(feed_source=LIVE_SOURCE), True),
        (hold_row(scheduler_hold=True), False),
    ]
    for row, expected in cases:
        install_daily_picks(tmp_path, monkeypatch, [row])
        assert _today_pick_ready() is expected, row


def test_data_hold_is_kept_while_feed_stays_degraded(store, monkeypatch):
    store.write_text(json.dumps([hold_row(hold_kind="data")]), encoding="utf-8")
    calls = stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    out = _run("registry")
    assert _is_hold(out)
    assert out.get("hold_kind") == "data"
    assert len(calls["pick"]) == 0


def test_model_hold_stays_final_when_live_feed_arrives(store, monkeypatch):
    store.write_text(json.dumps([hold_row(hold_kind="model")]), encoding="utf-8")
    calls = stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    out = _run(LIVE_SOURCE)
    assert _is_hold(out)
    assert out.get("hold_kind") == "model"
    assert calls["select"] == []


def test_new_daily_payload_persists_feed_source(store, monkeypatch):
    stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    _run("taostats")
    row = json.loads(store.read_text(encoding="utf-8"))[-1]
    assert row.get("feed_source") == "taostats"


def test_no_subnets_hold_is_data_and_retries_when_live_subnets_arrive(store, monkeypatch):
    from internal.learning import prediction_loop
    captured = {}

    def _capture_hold(*args, **kwargs):
        captured["kwargs"] = kwargs
        return None

    monkeypatch.setattr(prediction_loop, "record_hold_decision", _capture_hold)
    first = engine.get_or_create_today_pick([], {}, **live_feed_kwargs(engine.get_or_create_today_pick))
    assert _is_hold(first)
    assert first.get("hold_kind") == "data"
    assert first.get("reason") == "No subnets available"
    # P2 on #1748: the HOLD call must stamp the operation date so a midnight
    # UTC rollover doesn't skew the soul-map/pending trail to the default day.
    assert captured["kwargs"].get("pick_date") == first.get("date"), (
        captured["kwargs"].get("pick_date"), first.get("date")
    )

    retry_calls = stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    second = engine.get_or_create_today_pick(
        SUBNETS, {}, **live_feed_kwargs(engine.get_or_create_today_pick, LIVE_SOURCE)
    )
    assert str(second["action"]).upper() == "LONG"
    assert retry_calls["select"] == [1]


def test_legacy_long_without_feed_source_regens_to_data_hold_on_non_live_feed(store, monkeypatch):
    legacy = published_row(
        timestamp_utc="2020-01-01T00:00:00Z",
        build_started_at="2020-01-01T00:00:00Z",
    )
    del legacy["feed_source"]
    store.write_text(json.dumps([legacy]), encoding="utf-8")
    stub_daily_engine(monkeypatch, valid_pick(**CONFIDENT))
    out = _run("registry")
    assert _is_hold(out)
    assert out.get("hold_kind") == "data"
    row = json.loads(store.read_text(encoding="utf-8"))[-1]
    assert str(row["action"]).upper() == "HOLD"
    assert row["pick"] is None
    assert row.get("hold_kind") == "data"
    assert row.get("feed_source") == "registry"
