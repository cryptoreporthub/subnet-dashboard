"""Portfolio lock contention, per-judge unreadable faults, and id normalization at the open boundary."""

from __future__ import annotations

import fcntl
import json

import pytest

import internal.judges.portfolios as portfolios
import internal.judges.postmortems as postmortems
import internal.judges.tracker as tracker

JUDGES = ("oracle", "echo", "pulse")


@pytest.fixture
def portfolio_path(tmp_path, monkeypatch):
    path = tmp_path / "judge_portfolios.json"
    monkeypatch.setattr(portfolios, "PORTFOLIOS_PATH", str(path))
    monkeypatch.setattr(postmortems, "POSTMORTEMS_DIR", str(tmp_path / "postmortems"))
    return path


def _prediction(pred_id="p-1", *, wrong: bool = False) -> dict:
    return {
        "id": pred_id,
        "netuid": 7,
        "name": "Contention Test",
        "direction": "up",
        "predicted_pct": 2.0,
        "reference_price": 100.0,
        "resolved_price": 90.0 if wrong else 110.0,
        "horizon_hours": 1,
        "outcome": "miss" if wrong else "hit",
        "correct": not wrong,
        "created_at": "2026-07-01T00:00:00Z",
    }


@pytest.fixture
def held_lock(portfolio_path, monkeypatch):
    monkeypatch.setattr(portfolios, "PORTFOLIOS_LOCK_TIMEOUT_SECONDS", 0.05)
    portfolio_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(str(portfolio_path) + ".lock", "a+", encoding="utf-8")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    yield handle
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    handle.close()


def _open_all(prediction):
    for judge in tracker.all_judges():
        assert judge.open_position(prediction, size=1.0) is not None


def test_resolve_under_contention_reports_every_judge_and_keeps_positions_open(portfolio_path, monkeypatch):
    prediction = _prediction(wrong=True)
    _open_all(prediction)
    monkeypatch.setattr(portfolios, "PORTFOLIOS_LOCK_TIMEOUT_SECONDS", 0.05)
    with open(str(portfolio_path) + ".lock", "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        summary = tracker.on_prediction_resolved(prediction)
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    assert summary["portfolios_unobservable"] is True
    for name in JUDGES:
        assert summary["judges"][name]["closed"] is None
        assert summary["judges"][name]["postmortem"] is None
        assert summary["judges"][name]["portfolio_error"] == "PortfolioLockTimeout"
    data = json.loads(portfolio_path.read_text(encoding="utf-8"))
    for name in JUDGES:
        assert len(data[name]["open_positions"]) == 1
        assert data[name]["closed_positions"] == []


def test_create_under_contention_returns_scores_and_marks_prediction(held_lock):
    prediction = _prediction("p-create")
    scores = tracker.on_prediction_created(prediction)
    assert set(scores) == set(JUDGES)
    assert prediction["judge_positions_open_error"] == "PortfolioLockTimeout"


def test_open_positions_for_prediction_still_raises_on_contention(held_lock):
    with pytest.raises(portfolios.PortfolioLockTimeout):
        portfolios.open_positions_for_prediction(_prediction("p-raise"), {})


def test_transient_fault_on_first_judge_does_not_skip_later_postmortems(portfolio_path, monkeypatch):
    prediction = _prediction(wrong=True)
    _open_all(prediction)
    good = portfolio_path.read_text(encoding="utf-8")
    real_close = portfolios.close_position
    calls = []

    def flaky_close(judge_name, *args, **kwargs):
        calls.append(judge_name)
        if len(calls) == 1:
            portfolio_path.write_text("{not json", encoding="utf-8")
            try:
                return real_close(judge_name, *args, **kwargs)
            finally:
                portfolio_path.write_text(good, encoding="utf-8")
        return real_close(judge_name, *args, **kwargs)

    monkeypatch.setattr(portfolios, "close_position", flaky_close)
    summary = tracker.on_prediction_resolved(prediction)

    assert calls[0] == "oracle"
    assert summary["portfolios_unobservable"] is True
    assert summary["judges"]["oracle"]["closed"] is None
    assert summary["judges"]["oracle"]["postmortem"] is None
    assert summary["judges"]["oracle"]["portfolio_error"] == "PortfolioUnreadable"
    for name in ("echo", "pulse"):
        assert summary["judges"][name]["closed"] is not None
        assert summary["judges"][name]["postmortem"] is not None
        assert "portfolio_error" not in summary["judges"][name]


@pytest.mark.parametrize("terminal_id", ["42", 43])
def test_open_position_ignores_whitespace_padded_id_of_resolved_prediction(portfolio_path, monkeypatch, terminal_id):
    import internal.learning.predictions_store as store

    monkeypatch.setattr(
        store,
        "load_predictions",
        lambda path=None, **_kwargs: {"predictions": [{"id": terminal_id, "status": "resolved", "outcome": "hit"}], "resolved": []},
    )
    padded = f" {terminal_id} "
    assert portfolios.open_position("oracle", _prediction(padded)) is None
    assert not portfolio_path.exists()


def test_tombstone_with_unnormalized_disk_key_blocks_reopen(portfolio_path):
    portfolio_path.write_text(
        json.dumps({"oracle": {"open_positions": [], "closed_positions": [], "closed_prediction_ids": {" 99 ": "2999-01-01T00:00:00Z"}}}),
        encoding="utf-8",
    )
    assert portfolios.open_position("oracle", _prediction("99")) is None
    data = json.loads(portfolio_path.read_text(encoding="utf-8"))
    assert data["oracle"]["open_positions"] == []
