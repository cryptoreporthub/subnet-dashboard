"""A resolved shadow, counterfactual or pump-desk row must not book a judge trade on replay.

Live opens skip these rows. The rebuild's resolved branch still closed them and
wrote postmortems. The live-miss case is the control: it must still book one trade
and one postmortem per judge, so the test can see the calls it forbids.
"""

import json

import pytest

from internal.council.replay import rebuild_judge_portfolios_from_stream
from internal.judges import postmortems

JUDGES = ("oracle", "echo", "pulse")


def _resolved_miss(**extra):
    row = {
        "id": "r-miss",
        "netuid": 1,
        "name": "A",
        "direction": "up",
        "predicted_pct": 3.0,
        "reference_price": 10.0,
        "horizon_hours": 1,
        "created_at": "2026-07-01T10:00:00Z",
        "status": "resolved",
        "actual_pct": -2.0,
        "outcome": "miss",
        "correct": False,
        "resolved_price": 9.8,
    }
    row.update(extra)
    return row


@pytest.fixture
def postmortem_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(postmortems, "record", lambda *args, **kwargs: calls.append(args))
    return calls


def _rebuild(tmp_path, rows):
    portfolios_path = tmp_path / "judge_portfolios.json"
    rebuild_judge_portfolios_from_stream(rows, portfolios_path=str(portfolios_path))
    return json.loads(portfolios_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "extra",
    [
        {"shadow": True},
        {"counterfactual": True},
        {"pick_source": "pump_combined_exp"},
    ],
    ids=["shadow", "counterfactual", "pump_desk"],
)
def test_resolved_non_book_row_books_no_judge_trade(tmp_path, postmortem_calls, extra):
    data = _rebuild(tmp_path, [_resolved_miss(**extra)])
    for judge in JUDGES:
        assert data.get(judge, {}).get("summary", {}).get("total_closed", 0) == 0
    assert postmortem_calls == []


def _pending(**extra):
    row = {
        "id": "p-pump",
        "netuid": 1,
        "name": "A",
        "direction": "up",
        "predicted_pct": 3.0,
        "reference_price": 10.0,
        "horizon_hours": 1,
        "created_at": "2026-07-01T10:00:00Z",
        "status": "pending",
    }
    row.update(extra)
    return row


def test_pending_pump_desk_row_opens_no_judge_position(tmp_path, postmortem_calls):
    data = _rebuild(tmp_path, [_pending(pick_source="pump_combined_exp")])
    for judge in JUDGES:
        assert data.get(judge, {}).get("open_positions", []) == []


def test_pending_live_row_opens_one_position_per_judge(tmp_path, postmortem_calls):
    data = _rebuild(tmp_path, [_pending(pick_source="council")])
    for judge in JUDGES:
        assert len(data.get(judge, {}).get("open_positions", [])) == 1


def test_resolved_live_miss_books_one_trade_and_postmortem_per_judge(tmp_path, postmortem_calls):
    data = _rebuild(tmp_path, [_resolved_miss()])
    for judge in JUDGES:
        assert data.get(judge, {}).get("summary", {}).get("total_closed", 0) == 1
    assert len(postmortem_calls) == len(JUDGES)
