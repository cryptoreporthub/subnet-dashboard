"""#1729 tests 1-2: the red-team floor must never lift a rejected pick."""

from __future__ import annotations

import pytest

from internal.council.red_team import audit_daily_pick


@pytest.mark.parametrize(
    "candidate",
    [
        {"netuid": 5, "name": "NoPrice", "price": None, "volume": 0, "confidence": 0.60},
        {"netuid": 0, "name": "Root", "price": 1.0, "volume": 0, "confidence": 0.60},
    ],
    ids=["price-missing", "not-tradable-root"],
)
def test_red_team_unapproved_not_resurrected_by_soft_haircut(candidate, monkeypatch):
    monkeypatch.setenv("RED_TEAM_MAX_HAIRCUT", "0.12")
    audit = audit_daily_pick(dict(candidate), [])
    assert audit["approved"] is False
    assert audit["adjusted_confidence"] == 0.0


def test_red_team_soft_haircut_floor_still_applies_to_clean_pick(monkeypatch):
    monkeypatch.setenv("RED_TEAM_MAX_HAIRCUT", "0.12")
    sn = {
        "netuid": 58,
        "name": "Thin",
        "price": 1.0,
        "volume": 113,
        "status": "at-risk",
        "risk_flags": ["pruning-risk"],
        "confidence": 0.50,
    }
    audit = audit_daily_pick(sn, [sn] * 3)
    assert audit["approved"] is True
    assert audit["adjusted_confidence"] == pytest.approx(0.44)
