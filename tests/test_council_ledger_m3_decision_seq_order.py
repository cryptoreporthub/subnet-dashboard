"""M3: ledger mirrors order by decision_seq, not wall clock, within one pick date."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from internal.council import daily_pick_engine as engine
from internal.council_ledger import outbox


@pytest.fixture
def picks_path(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    return path


def _row(seq: int | None, offset_min: int, netuid: int, *, hold: bool = False) -> dict:
    stamp = (datetime.now(timezone.utc) + timedelta(minutes=offset_min)).isoformat().replace("+00:00", "Z")
    row = {"date": engine._today_str(), "action": "LONG", "pick": {"netuid": netuid}, "build_started_at": stamp, "timestamp_utc": stamp}
    if seq is not None:
        row["decision_seq"] = seq
    if hold:
        row["scheduler_hold"] = True
    return row


@pytest.mark.parametrize(
    ("disk_spec", "incoming_spec", "want_saved", "want_seq", "want_netuid"),
    [
        pytest.param((1, 0, False), (2, -5, False), True, 2, 9, id="higher_seq_beats_later_ts"),
        pytest.param((3, -5, False), (2, 0, False), False, 3, 8, id="lower_seq_refused_with_later_ts"),
        pytest.param((None, 0, False), (None, -5, False), False, None, 8, id="timestamp_order_without_seq"),
        pytest.param((2, -5, True), (1, 0, False), False, 2, 8, id="older_seq_refused_over_newer_hold"),
        pytest.param((None, 0, False), (2, -5, False), True, 2, 9, id="seq_accepted_over_seqless_later_ts"),
    ],
)
def test_save_ordering(picks_path, disk_spec, incoming_spec, want_saved, want_seq, want_netuid):
    d_seq, d_min, d_hold = disk_spec
    i_seq, i_min, i_hold = incoming_spec
    picks_path.write_text(json.dumps([_row(d_seq, d_min, 8, hold=d_hold)]), encoding="utf-8")

    saved = engine._save([_row(i_seq, i_min, 9, hold=i_hold)], target_date=engine._today_str(), source="ledger_outbox")

    assert saved is want_saved
    on_disk = json.loads(picks_path.read_text(encoding="utf-8"))[0]
    assert on_disk.get("decision_seq") == want_seq
    assert on_disk["pick"]["netuid"] == want_netuid


def test_mirror_persists_decision_seq_on_saved_row(picks_path):
    today = engine._today_str()
    payload = {"decision_seq": 7, "daily_pick_row": _row(None, 0, 8)}

    result = outbox._drain_decision(object(), payload, pick_date=today, today_utc=today)

    assert result == {"done": True, "reason": "decision_mirrored"}
    assert json.loads(picks_path.read_text(encoding="utf-8"))[0]["decision_seq"] == 7
