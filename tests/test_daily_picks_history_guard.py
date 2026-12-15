"""INTAKE 24 (#1720): an unreadable daily_picks.json must never be overwritten or wiped."""

from __future__ import annotations

import builtins
import errno
import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import internal.council.daily_pick_engine as engine
import internal.learning.ledger_heal as ledger_heal


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _yesterday() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _history_row() -> dict:
    return {"date": _yesterday(), "action": "LONG", "pick": {"subnet": {"netuid": 7}}}


def _published_today(netuid: int = 8, age_seconds: int = 600) -> dict:
    stamp = _iso(datetime.now(timezone.utc) - timedelta(seconds=age_seconds))
    return {
        "date": _today(),
        "action": "LONG",
        "pick": {"subnet": {"netuid": netuid}, "final_confidence": 0.9},
        "build_started_at": stamp,
        "timestamp_utc": stamp,
    }


def _incoming_today(netuid: int = 99) -> dict:
    stamp = _iso(datetime.now(timezone.utc))
    return {
        "date": _today(),
        "action": "LONG",
        "pick": {"subnet": {"netuid": netuid}, "final_confidence": 0.9},
        "build_started_at": stamp,
        "timestamp_utc": stamp,
    }


@pytest.fixture
def picks(tmp_path, monkeypatch):
    path = tmp_path / "daily_picks.json"
    monkeypatch.setenv("DAILY_PICKS_PATH", str(path))
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    monkeypatch.setattr(ledger_heal, "DAILY_PICKS_PATH", str(path))
    return path


def _fail_next_reads(monkeypatch, path, failures: int) -> None:
    """Make the next ``failures`` text reads of ``path`` raise EIO, then behave normally."""
    real_open = builtins.open
    left = {"n": failures}

    def flaky_open(file, mode="r", *args, **kwargs):
        if str(file) == str(path) and "r" in mode and left["n"] > 0:
            left["n"] -= 1
            raise OSError(errno.EIO, "Input/output error")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)


def test_save_refuses_to_overwrite_truncated_corrupt_file(picks):
    truncated = '[{"date": "2026-01-01", "action": "LONG", "pi'
    picks.write_text(truncated, encoding="utf-8")

    wrote = engine._save([_incoming_today()])

    assert wrote is False
    assert picks.read_text(encoding="utf-8") == truncated


def test_save_refuses_to_overwrite_on_transient_oserror_and_recovers_next_tick(picks, monkeypatch):
    history = [_history_row(), _published_today(netuid=8)]
    picks.write_text(json.dumps(history), encoding="utf-8")
    before = picks.read_bytes()

    _fail_next_reads(monkeypatch, picks, failures=1)
    first = engine._save([_incoming_today(netuid=99)])

    assert first is False
    assert picks.read_bytes() == before

    second = engine._save([_incoming_today(netuid=99)])

    assert second is True
    saved = json.loads(picks.read_text(encoding="utf-8"))
    assert [row["date"] for row in saved] == [_yesterday(), _today()]
    assert saved[0] == _history_row()
    assert saved[1]["pick"]["subnet"]["netuid"] == 99


@pytest.mark.parametrize("content", ["", "  \n\t", '{"date": "x"}', '"just a string"', "null"])
def test_save_refuses_to_overwrite_non_list_or_empty_file(picks, content):
    picks.write_text(content, encoding="utf-8")

    wrote = engine._save([_incoming_today()])

    assert wrote is False
    assert picks.read_text(encoding="utf-8") == content


def test_get_or_create_fails_closed_on_prelock_transient_oserror(picks, monkeypatch):
    published = [_history_row(), _published_today(netuid=8)]
    picks.write_text(json.dumps(published), encoding="utf-8")
    before = picks.read_bytes()

    scored = []
    predictions = []
    monkeypatch.setattr(engine, "publish_gate_fraction", lambda: 0.0)
    monkeypatch.setattr(
        engine, "directional_publish_guard", lambda _pick: {"approved": True, "reason": ""}
    )

    def select(_subnets, _ctx):
        scored.append(1)
        return {"action": "long", "final_confidence": 0.9, "subnet": {"netuid": 54, "price": 1.0}}

    monkeypatch.setattr(engine, "select_daily_pick", select)
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction",
        lambda *_a, **_k: predictions.append("pick"),
    )
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_hold_decision",
        lambda *_a, **_k: predictions.append("hold"),
    )

    _fail_next_reads(monkeypatch, picks, failures=1)
    out = engine.get_or_create_today_pick([{"netuid": 54, "price": 1.0}], {})

    assert out["action"] == "HOLD"
    assert out["pick"] is None
    assert out["persisted"] is False
    assert picks.read_bytes() == before
    assert scored == []
    assert predictions == []

    _fail_next_reads(monkeypatch, picks, failures=1)
    hold = engine.write_scheduler_hold("tick timed out")

    assert hold["action"] == "HOLD"
    assert hold["persisted"] is False
    assert picks.read_bytes() == before
    assert predictions == []


def test_missing_file_still_starts_fresh(picks):
    assert not picks.exists()

    wrote = engine._save([_incoming_today(netuid=5)])

    assert wrote is True
    saved = json.loads(picks.read_text(encoding="utf-8"))
    assert len(saved) == 1
    assert saved[0]["date"] == _today()
    assert saved[0]["pick"]["subnet"]["netuid"] == 5


def test_save_and_ledger_heal_use_fsynced_safe_write_json(picks, monkeypatch):
    fsynced_inodes = set()
    real_fsync = os.fsync

    def recording_fsync(fd):
        fsynced_inodes.add(os.fstat(fd).st_ino)
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", recording_fsync)

    assert engine._save([_incoming_today(netuid=5)]) is True
    assert os.stat(picks).st_ino in fsynced_inodes

    fsynced_inodes.clear()
    assert ledger_heal._downgrade_today_to_hold(reason="epoch reset") is True
    assert os.stat(picks).st_ino in fsynced_inodes
    saved = json.loads(picks.read_text(encoding="utf-8"))
    assert saved[-1]["action"] == "HOLD"
    assert saved[-1]["pick"] is None
    assert saved[-1]["reason"] == "epoch reset"


def test_locked_daily_picks_does_not_swallow_permanent_oserror(picks, monkeypatch):
    def broken_flock(_fd, _op):
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr("fcntl.flock", broken_flock)

    started = time.monotonic()
    with pytest.raises(OSError) as excinfo:
        with engine._locked_daily_picks(str(picks)):
            pytest.fail("lock must not be reported as acquired")
    elapsed = time.monotonic() - started

    assert not isinstance(excinfo.value, TimeoutError)
    assert excinfo.value.errno == errno.EBADF
    assert elapsed < 2.0


def test_read_endpoints_never_500_when_daily_picks_corrupt(picks, monkeypatch):
    import server
    from internal.learning.routes import _load_today_pick_payload_lite

    picks.write_text(json.dumps([1, "not-a-row", None]), encoding="utf-8")
    monkeypatch.setattr(
        server,
        "_get_subnets_with_source",
        lambda *_a, **_k: ([{"netuid": 5, "name": "Five", "emission": 1.0}], "test"),
    )

    assert _load_today_pick_payload_lite() == {}

    client = TestClient(server.app, raise_server_exceptions=False)
    resp = client.get("/api/top-pick/day")

    assert resp.status_code == 200
    assert resp.json()["picks"][0]["subnet"]["netuid"] == 5


_RACE_BYTES = b'[{"date": "2026-01-01", "action": "LONG", "pi'
_RACE_SUBNETS = [{"netuid": 54, "price": 1.0}]


def _arm_corrupting_select(monkeypatch, picks):
    """History is valid at entry; select_daily_pick corrupts it, then returns a LONG pick."""
    predictions = []
    monkeypatch.setattr(engine, "publish_gate_fraction", lambda: 0.0)
    monkeypatch.setattr(
        engine, "directional_publish_guard", lambda _pick: {"approved": True, "reason": ""}
    )
    monkeypatch.setattr(engine, "classify_regime", lambda _ctx: "test")
    monkeypatch.setattr(engine, "get_rotation_summary", lambda _subnets: {})
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction",
        lambda *_a, **_k: predictions.append("pick"),
    )
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_hold_decision",
        lambda *_a, **_k: predictions.append("hold"),
    )

    def select(_subnets, _ctx):
        picks.write_bytes(_RACE_BYTES)
        return {"action": "long", "final_confidence": 0.9, "subnet": {"netuid": 54, "price": 1.0}}

    monkeypatch.setattr(engine, "select_daily_pick", select)
    return predictions


def test_get_or_create_refused_save_never_returns_unsaved_pick(picks, monkeypatch):
    picks.write_text(json.dumps([_history_row()]), encoding="utf-8")
    predictions = _arm_corrupting_select(monkeypatch, picks)

    out = engine.get_or_create_today_pick(_RACE_SUBNETS, {})

    exposed = [out.get("action")]
    for block in (out.get("pick"), out.get("candidate")):
        if isinstance(block, dict):
            exposed += [block.get("action"), block.get("direction")]
    assert not {str(v).upper() for v in exposed} & {"LONG", "SHORT"}, exposed
    assert out.get("persisted") is False
    assert out["pick"] is None
    assert picks.read_bytes() == _RACE_BYTES
    assert predictions == []


def test_scheduler_hold_refused_save_never_returns_pre_save_row(picks, monkeypatch):
    previous = {
        "date": _today(),
        "action": "HOLD",
        "reason": "previous tick hold",
        "pick": None,
        "candidate": None,
        "scheduler_hold": True,
        "build_started_at": _iso(datetime.now(timezone.utc) - timedelta(seconds=600)),
    }
    picks.write_text(json.dumps([_history_row(), previous]), encoding="utf-8")
    real_upsert = engine._upsert_today

    def corrupt_then_upsert(records, payload):
        picks.write_bytes(_RACE_BYTES)
        return real_upsert(records, payload)

    monkeypatch.setattr(engine, "_upsert_today", corrupt_then_upsert)

    out = engine.write_scheduler_hold("tick timed out")

    assert out.get("persisted") is False
    assert out.get("reason") != previous["reason"]
    assert picks.read_bytes() == _RACE_BYTES


def test_scheduler_hold_transient_then_readable_without_row_reports_save_refused(picks, monkeypatch):
    picks.write_text(json.dumps([_history_row()]), encoding="utf-8")
    real_load_checked = engine._load_checked
    calls = {"n": 0}

    def load_checked(path=None):
        calls["n"] += 1
        if calls["n"] == 2:
            return "transient", [], "EIO"
        return real_load_checked(path)

    monkeypatch.setattr(engine, "_load_checked", load_checked)

    out = engine.write_scheduler_hold("tick timed out")

    assert out["reason"] == "save_refused"
    assert out["persisted"] is False
    assert out["pick"] is None
    assert json.loads(picks.read_text(encoding="utf-8")) == [_history_row()]


def test_story_path_gets_no_long_pick_after_refused_save(picks, monkeypatch):
    from internal.learning.story_path import build_story_path

    picks.write_text(json.dumps([_history_row()]), encoding="utf-8")
    _arm_corrupting_select(monkeypatch, picks)
    monkeypatch.setattr("internal.subnets.feed.load_pick_subnets", lambda *_a, **_k: _RACE_SUBNETS)

    result = build_story_path()

    assert str(result.get("action")).upper() not in {"LONG", "SHORT", "BUY"}
    assert result.get("netuid") is None
    assert result.get("pick") is None
    assert result["data_available"] is False
    assert result["steps"] == []
    assert picks.read_bytes() == _RACE_BYTES
