"""§32 — pick explain API."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from server import app

client = TestClient(app)

_TODAY = datetime.now(timezone.utc).date().isoformat()

_FIXTURE_SCORE = {
    "total_score": 88.5,
    "confidence": 0.82,
    "expert_contributions": {},
    "scenario_tags": [],
    "signal_impact": {},
}

# Survives tradable_subnets filter (integer netuid > 0).
_FIXTURE_SUBNET = {"netuid": 42, "name": "MockNet", "symbol": "MOCK", "price": 1.0}


# ---------------------------------------------------------------------------
# Original tests (preserved)
# ---------------------------------------------------------------------------


def test_pick_explain_returns_ok():
    resp = client.get("/api/pick-explain/1")
    assert resp.status_code == 200
    body = resp.json()
    assert body.get("status") in ("ok", "not_found")
    if body.get("status") == "ok":
        assert body.get("verdict") in (
            "published",
            "gated_candidate",
            "not_today_pick",
        )
        assert "blockers" in body


def test_explain_subnet_not_found():
    from internal.council.pick_explain import explain_subnet

    out = explain_subnet(99999, [])
    assert out["status"] == "not_found"


def test_explain_blockers_dedupe_audit_gate():
    from internal.council.pick_explain import _unique_blockers

    blockers = _unique_blockers(
        [
            "Confidence 29% below 45% audit gate — no long call published",
            "Confidence 29% below 45% audit gate",
            "Thin volume: $1,573 < $5k",
        ]
    )
    assert len(blockers) == 2
    assert any("Thin volume" in b for b in blockers)


@pytest.mark.parametrize(
    "pick_netuid,candidate_netuid,verdict",
    [(42, None, "published"), (None, 42, "gated_candidate"), (99, None, "not_today_pick")],
)
def test_pick_explain_verdicts(pick_netuid, candidate_netuid, verdict):
    today = {
        "date": _TODAY,
        "pick": {"subnet": {"netuid": pick_netuid}} if pick_netuid else None,
        "candidate": {"subnet": {"netuid": candidate_netuid}} if candidate_netuid else None,
    }
    with (
        patch("server._display_subnets", return_value=([_FIXTURE_SUBNET], "mock")),
        patch("server._market_context_with_weights", return_value={"weights": {}}),
        patch("internal.council.pick_explain.score_subnet_for_day", return_value=_FIXTURE_SCORE),
        patch(
            "internal.council.pick_explain.audit_daily_pick",
            return_value={"adjusted_confidence": 0.82, "concerns": []},
        ),
        patch("internal.council.daily_pick_engine.get_today_pick_readonly", return_value=today),
    ):
        resp = client.get("/api/pick-explain/42")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["verdict"] == verdict


def test_pick_explain_handles_get_subnets_exception():
    """Verify Patch B': if _display_subnets raises an exception,
    api_pick_explain catches it and returns a 200 JSON error payload rather than 500.
    """
    with patch("server._display_subnets", side_effect=RuntimeError("Subnet feed failure")):
        resp = client.get("/api/pick-explain/42")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"status": "error", "netuid": 42, "error": "Subnet feed failure"}


def test_pick_explain_handles_market_context_exception():
    """Verify Patch B': if _market_context_with_weights raises an exception,
    api_pick_explain catches it and returns a 200 JSON error payload rather than 500.
    """
    with (
        patch("server._display_subnets", return_value=([_FIXTURE_SUBNET], "mock")),
        patch("server._market_context_with_weights", side_effect=ValueError("Market context calc failed")),
    ):
        resp = client.get("/api/pick-explain/42")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"status": "error", "netuid": 42, "error": "Market context calc failed"}
