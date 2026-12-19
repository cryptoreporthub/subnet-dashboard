"""#1729 tests 5, 6, 9, 12: the shared publish predicate and the cached-row gate."""

from __future__ import annotations

import math

import pytest

import internal.council.daily_pick_engine as engine
from tests.fail_closed_testutil import (
    BAD_SOURCES,
    LIVE_SOURCE,
    LIVE_SOURCES,
    SUBNETS,
    hold_row,
    install_daily_picks,
    live_feed_kwargs,
    published_row,
    stub_daily_engine,
    valid_pick,
)


def _bullish(pct=2.0):
    return {"net_direction": "bullish", "net_predicted_pct": pct}


# Each mutation breaks exactly one rule of the issue's predicate.
def _unapproved(p):
    p["audit"] = {"approved": False, "concerns": ["x"], "adjusted_confidence": 0.0}


def _no_audit(p):
    p.pop("audit")


def _approved_truthy_not_true(p):
    p["audit"] = {"approved": "yes"}


def _no_price(p):
    p["prediction"] = {"statement": "x"}


def _zero_price(p):
    p["prediction"]["reference_price"] = 0


def _nan_price(p):
    p["prediction"]["reference_price"] = math.nan


def _bool_price(p):
    p["prediction"]["reference_price"] = True


def _no_prediction(p):
    p["prediction"] = None


def _no_direction(p):
    p["signal_impact"] = {}


def _neutral(p):
    p["signal_impact"] = {"net_direction": "neutral", "net_predicted_pct": 1.0}


def _below_gate(p):
    p["final_confidence"] = 0.10


def _root(p):
    p["subnet"] = {"netuid": 0, "name": "Root"}


BAD_PICKS = [
    pytest.param(_unapproved, id="unapproved"),
    pytest.param(_no_audit, id="no-audit"),
    pytest.param(_approved_truthy_not_true, id="approved-not-literal-true"),
    pytest.param(_no_price, id="no-price"),
    pytest.param(_zero_price, id="zero-price"),
    pytest.param(_nan_price, id="nan-price"),
    pytest.param(_bool_price, id="bool-price"),
    pytest.param(_no_prediction, id="no-prediction"),
    pytest.param(_no_direction, id="no-direction"),
    pytest.param(_neutral, id="neutral-direction"),
]


def test_publish_blockers_valid_live_pick_has_none():
    from internal.council.publish_gate import publish_blockers

    assert publish_blockers(valid_pick(), feed_source=LIVE_SOURCE) == []


@pytest.mark.parametrize("mutate", BAD_PICKS + [
    pytest.param(_below_gate, id="below-gate"),
    pytest.param(_root, id="root-subnet"),
])
def test_publish_blockers_each_rule_blocks(mutate):
    from internal.council.publish_gate import publish_blockers

    pick = valid_pick()
    mutate(pick)
    blockers = publish_blockers(pick, feed_source=LIVE_SOURCE)
    assert isinstance(blockers, list) and blockers


def test_publish_blockers_price_argument_overrides_prediction_price():
    from internal.council.publish_gate import publish_blockers

    pick = valid_pick(prediction={"statement": "x"})
    assert publish_blockers(pick, feed_source=LIVE_SOURCE, price=1.5) == []
    assert publish_blockers(pick, feed_source=LIVE_SOURCE, price=math.inf)
    assert publish_blockers(pick, feed_source=LIVE_SOURCE, price=-1.0)


@pytest.mark.parametrize(
    "signal_impact",
    [
        pytest.param({}, id="empty"),
        pytest.param(None, id="none"),
        pytest.param({"net_direction": "neutral", "net_predicted_pct": 0.0}, id="neutral"),
        pytest.param({"net_direction": "neutral", "net_predicted_pct": 3.0}, id="neutral-positive-pct"),
        pytest.param({"net_direction": "unknown", "net_predicted_pct": 3.0}, id="unknown"),
        pytest.param({"net_direction": "bullish"}, id="bullish-without-pct"),
        pytest.param({"net_direction": "bullish", "net_predicted_pct": -0.1}, id="bullish-negative-pct"),
        pytest.param({"net_direction": "bearish", "net_predicted_pct": 3.0}, id="bearish"),
    ],
)
def test_publish_blockers_requires_explicit_bullish(signal_impact):
    from internal.council.publish_gate import publish_blockers

    blockers = publish_blockers(
        valid_pick(signal_impact=signal_impact), feed_source=LIVE_SOURCE
    )
    assert blockers


@pytest.mark.parametrize(
    "signal_impact",
    [_bullish(0.0), _bullish(2.0), {"net_direction": "BULLISH", "net_predicted_pct": 1.0}],
    ids=["zero-pct", "positive-pct", "case-insensitive"],
)
def test_publish_blockers_explicit_bullish_passes(signal_impact):
    from internal.council.publish_gate import publish_blockers

    assert publish_blockers(valid_pick(signal_impact=signal_impact), feed_source=LIVE_SOURCE) == []


@pytest.mark.parametrize("source", BAD_SOURCES + ("  Registry ", "STATIC-FALLBACK"))
def test_publish_blockers_fail_closed_on_degraded_feed(source):
    from internal.council.publish_gate import publish_blockers

    assert publish_blockers(valid_pick(), feed_source=source)


@pytest.mark.parametrize("source", LIVE_SOURCES + ("TaoStats", " live "))
def test_publish_blockers_accepts_live_feed_normalized(source):
    from internal.council.publish_gate import publish_blockers

    assert publish_blockers(valid_pick(), feed_source=source) == []


@pytest.mark.parametrize("mutate", BAD_PICKS)
def test_published_pick_fails_gate_rejects_unapproved_missing_direction_or_no_price(mutate):
    pick = valid_pick()
    mutate(pick)
    row = published_row(pick, feed_source=LIVE_SOURCE)
    assert engine._published_pick_fails_gate(row) is True


def test_published_pick_fails_gate_valid_row_passes():
    assert engine._published_pick_fails_gate(published_row(feed_source=LIVE_SOURCE)) is False


@pytest.mark.parametrize("mutate", BAD_PICKS)
def test_published_pick_fails_gate_legacy_cached_long_without_feed_source(mutate):
    pick = valid_pick()
    mutate(pick)
    row = published_row(pick, feed_source=None)
    assert engine._published_pick_fails_gate(row) is True


def test_published_pick_fails_gate_valid_row_without_feed_source_is_not_published():
    assert engine._published_pick_fails_gate(published_row(feed_source=None)) is True


@pytest.mark.parametrize("source", ["registry", "static-fallback", "none", "unknown", "error"])
def test_published_pick_fails_gate_enforces_feed_source_when_row_has_one(source):
    assert engine._published_pick_fails_gate(published_row(feed_source=source)) is True


def test_published_pick_fails_gate_live_feed_source_row_passes():
    assert engine._published_pick_fails_gate(published_row(feed_source=LIVE_SOURCE)) is False


def test_published_pick_fails_gate_ignores_hold_rows():
    assert engine._published_pick_fails_gate(hold_row()) is False


def test_get_today_pick_readonly_valid_row_returned_unchanged(tmp_path, monkeypatch):
    from internal.council.daily_pick_engine import get_today_pick_readonly

    path = install_daily_picks(tmp_path, monkeypatch, [published_row()])
    before = path.read_bytes()
    out = get_today_pick_readonly()
    assert out["pick"]["subnet"]["netuid"] == 7
    assert path.read_bytes() == before


@pytest.mark.parametrize("mutate", BAD_PICKS)
def test_get_today_pick_readonly_coerces_bad_long_to_hold_without_writing(
    mutate, tmp_path, monkeypatch
):
    from internal.council.daily_pick_engine import get_today_pick_readonly

    pick = valid_pick()
    mutate(pick)
    path = install_daily_picks(tmp_path, monkeypatch, [published_row(pick)])
    before = path.read_bytes()
    out = get_today_pick_readonly()
    assert str(out["action"]).upper() == "HOLD"
    assert not out.get("pick")
    assert path.read_bytes() == before


def test_get_today_pick_readonly_no_row_returns_unpersisted_hold(tmp_path, monkeypatch):
    from internal.council.daily_pick_engine import get_today_pick_readonly

    path = install_daily_picks(tmp_path, monkeypatch)
    out = get_today_pick_readonly()
    assert str(out["action"]).upper() == "HOLD"
    assert not out.get("pick")
    assert not path.exists()


@pytest.mark.parametrize(
    "action",
    [
        pytest.param("HOLD", id="hold"),
        pytest.param(None, id="action-missing"),
        pytest.param("", id="action-empty"),
        pytest.param("SHORT", id="short"),
        pytest.param("unknown", id="unknown"),
    ],
)
def test_get_today_pick_readonly_strips_pick_unless_long_or_buy(
    action, tmp_path, monkeypatch
):
    from internal.council.daily_pick_engine import get_today_pick_readonly

    row = hold_row(pick=valid_pick(), feed_source=LIVE_SOURCE)
    row["action"] = action
    path = install_daily_picks(tmp_path, monkeypatch, [row])
    before = path.read_bytes()
    out = get_today_pick_readonly()
    assert out.get("pick") is None
    assert path.read_bytes() == before


def test_get_today_pick_readonly_keeps_hold_kind_when_row_has_pick_without_live_source(
    tmp_path, monkeypatch
):
    from internal.council.daily_pick_engine import get_today_pick_readonly

    row = hold_row(
        pick=valid_pick(),
        hold_kind="model",
        reason="low confidence",
        feed_source=None,
    )
    path = install_daily_picks(tmp_path, monkeypatch, [row])
    before = path.read_bytes()
    out = get_today_pick_readonly()
    assert str(out["action"]).upper() == "HOLD"
    assert out.get("hold_kind") == "model"
    assert out.get("reason") == "low confidence"
    assert out.get("persisted") is not False
    assert out.get("pick") is None
    assert path.read_bytes() == before


def test_valid_live_bullish_approved_pick_publishes(tmp_path, monkeypatch):
    install_daily_picks(tmp_path, monkeypatch)
    calls = stub_daily_engine(monkeypatch, valid_pick())
    out = engine.get_or_create_today_pick(
        SUBNETS, {}, **live_feed_kwargs(engine.get_or_create_today_pick)
    )
    assert str(out["action"]).upper() == "LONG"
    assert out["pick"]["subnet"]["netuid"] == 7
    assert len(calls["pick"]) == 1
    assert calls["hold"] == []
    # P2 on #1748: the engine must stamp the operation date on the record_pick
    # call (matching _save's target_date), not rely on record_pick's UTC-today
    # default — a UTC rollover could stamp a different day.
    recorded_kwargs = calls["pick"][0][1]
    assert recorded_kwargs.get("pick_date") == out["date"], (
        recorded_kwargs.get("pick_date"), out.get("date")
    )
