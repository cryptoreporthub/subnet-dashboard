"""M3: ledger mirrors order by decision_seq, not wall clock, within one pick date."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from internal.council import daily_pick_engine as engine
from internal.council_ledger import outbox


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _row(seq: int | None, started: datetime, netuid: int) -> dict:
    row = {
        "date": engine._today_str(),
        "action": "LONG",
        "pick": {"netuid": netuid},
        "build_started_at": _iso(started),
        "timestamp_utc": _iso(started),
    }
    if seq is not None:
        row["decision_seq"] = seq
    return row


def test_higher_seq_wins_even_with_earlier_timestamp(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    now = datetime.now(timezone.utc)
    later_ts_lower_seq = _row(1, now, netuid=8)
    earlier_ts_higher_seq = _row(2, now - timedelta(minutes=5), netuid=9)
    path.write_text(json.dumps([later_ts_lower_seq]), encoding="utf-8")

    assert engine._save([earlier_ts_higher_seq], target_date=engine._today_str(), source="ledger_outbox")

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved[0]["decision_seq"] == 2
    assert saved[0]["pick"]["netuid"] == 9


def test_lower_seq_is_refused_even_with_later_timestamp(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    now = datetime.now(timezone.utc)
    path.write_text(json.dumps([_row(3, now - timedelta(minutes=5), netuid=8)]), encoding="utf-8")

    refused = engine._save(
        [_row(2, now, netuid=9)], target_date=engine._today_str(), source="ledger_outbox"
    )

    assert refused is False
    assert json.loads(path.read_text(encoding="utf-8"))[0]["decision_seq"] == 3


def test_timestamp_order_still_applies_without_seq(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    now = datetime.now(timezone.utc)
    path.write_text(json.dumps([_row(None, now, netuid=8)]), encoding="utf-8")

    refused = engine._save(
        [_row(None, now - timedelta(minutes=5), netuid=9)],
        target_date=engine._today_str(),
        source="ledger_outbox",
    )

    assert refused is False


def test_mirror_persists_decision_seq_on_saved_row(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    now = datetime.now(timezone.utc)
    payload = {"decision_seq": 7, "daily_pick_row": _row(None, now, netuid=8)}

    result = outbox._drain_decision(
        object(),
        payload,
        pick_date=engine._today_str(),
        today_utc=engine._today_str(),
    )

    assert result == {"done": True, "reason": "decision_mirrored"}
    assert json.loads(path.read_text(encoding="utf-8"))[0]["decision_seq"] == 7


def test_older_ledger_seq_cannot_overwrite_newer_hold(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    now = datetime.now(timezone.utc)
    hold = _row(2, now - timedelta(minutes=5), netuid=8)
    hold["scheduler_hold"] = True
    path.write_text(json.dumps([hold]), encoding="utf-8")

    saved = engine._save(
        [_row(1, now, netuid=9)], target_date=engine._today_str(), source="ledger_outbox"
    )

    assert saved is False
    assert json.loads(path.read_text(encoding="utf-8"))[0]["decision_seq"] == 2


def test_ledger_seq_is_not_refused_by_a_seqless_row_with_a_later_timestamp(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    now = datetime.now(timezone.utc)
    path.write_text(json.dumps([_row(None, now, netuid=8)]), encoding="utf-8")

    saved = engine._save(
        [_row(2, now - timedelta(minutes=5), netuid=9)],
        target_date=engine._today_str(),
        source="ledger_outbox",
    )

    assert saved is True
    assert json.loads(path.read_text(encoding="utf-8"))[0]["decision_seq"] == 2
