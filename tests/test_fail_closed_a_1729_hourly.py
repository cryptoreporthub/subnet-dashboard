"""#1729 tests 4, 7, 8, 9, 10: select_hourly_pick fails closed and keys its cache on the feed."""

from __future__ import annotations

import pytest

from internal.council.hourly_pick import clear_hourly_pick_cache, select_hourly_pick
from tests.fail_closed_testutil import (
    BAD_SOURCES,
    LIVE_SOURCE,
    LIVE_SOURCES,
    SUBNETS,
    live_feed_kwargs,
    stub_hourly_scoring,
)


def _pick(source=LIVE_SOURCE, subnets=SUBNETS):
    return select_hourly_pick(
        subnets, {}, **live_feed_kwargs(select_hourly_pick, source)
    )


def _is_hold(pick) -> bool:
    return str(pick["action"]).upper() == "HOLD"


@pytest.fixture(autouse=True)
def _fresh_cache():
    clear_hourly_pick_cache()
    yield
    clear_hourly_pick_cache()


def test_hourly_pick_holds_when_red_team_unapproved(monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=False)
    pick = _pick()
    assert _is_hold(pick)
    assert pick["hold_reason"]


def test_hourly_pick_approved_pair_publishes_long(monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    pick = _pick()
    assert pick["action"] == "long"
    assert pick.get("hold_reason") is None


@pytest.mark.parametrize(
    "stub",
    [
        pytest.param({"price": None}, id="no-price"),
        pytest.param({"price": 0.0}, id="zero-price"),
        pytest.param({"price": float("nan")}, id="nan-price"),
        pytest.param({"signal_impact": None}, id="no-signal-impact"),
        pytest.param({"signal_impact": {}}, id="empty-signal-impact"),
        pytest.param(
            {"signal_impact": {"net_direction": "neutral", "net_predicted_pct": 1.0}},
            id="neutral",
        ),
        pytest.param({"signal_impact": {"net_direction": "bullish"}}, id="bullish-without-pct"),
    ],
)
def test_hourly_pick_holds_without_price_or_explicit_bullish_direction(stub, monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True, **stub)
    assert _is_hold(_pick())


@pytest.mark.parametrize("source", BAD_SOURCES)
def test_hourly_pick_holds_on_static_fallback_registry_unknown_or_stale_feed(source, monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    assert _is_hold(_pick(source))


@pytest.mark.parametrize("source", LIVE_SOURCES)
def test_valid_live_bullish_approved_hourly_pick_publishes(source, monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    assert _pick(source)["action"] == "long"


def test_hourly_pick_cache_isolated_by_feed_source_live_then_registry(monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    assert _pick(LIVE_SOURCE)["action"] == "long"
    assert _is_hold(_pick("registry"))


def test_hourly_pick_cache_isolated_by_feed_source_registry_then_live(monkeypatch):
    stub_hourly_scoring(monkeypatch, confidence=0.9, approved=True)
    assert _is_hold(_pick("registry"))
    assert _pick(LIVE_SOURCE)["action"] == "long"


_TWO = [
    {"netuid": 1, "name": "Leader", "symbol": "L", "price": 2.0, "volume": 9000, "emission": 3.0},
    {"netuid": 2, "name": "Runner", "symbol": "R", "price": 2.0, "volume": 9000, "emission": 2.0},
]


@pytest.mark.parametrize(
    "leader_conf, runner_conf, winner",
    [(0.45, 0.62, 2), (0.70, 0.50, 1)],
    ids=["runner-up-wins-tie-break", "leader-kept"],
)
def test_tie_break_swap_is_audited_with_runner_up_confidence(
    leader_conf, runner_conf, winner, monkeypatch
):
    stub_hourly_scoring(monkeypatch)

    def score(sn, ctx):
        leader = sn["netuid"] == 1
        return {
            "total_score": 80.0 if leader else 79.0,
            "confidence": leader_conf if leader else runner_conf,
            "expert_contributions": {},
            "scenario_tags": {},
        }

    monkeypatch.setattr("internal.council.hourly_pick.score_subnet_for_hour", score)
    # Real red-team: the audit must see the swapped subnet, not the leader.
    from internal.council.red_team import audit_daily_pick

    monkeypatch.setattr("internal.council.hourly_pick.audit_daily_pick", audit_daily_pick)

    pick = select_hourly_pick(_TWO, {})
    assert pick["subnet"]["netuid"] == winner
    assert pick["final_confidence"] == pytest.approx(runner_conf if winner == 2 else leader_conf)
    assert pick["tie_break"]["winner_changed"] is (winner == 2)
