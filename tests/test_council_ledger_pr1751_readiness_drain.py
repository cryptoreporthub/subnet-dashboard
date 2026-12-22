"""PR #1751: a committed decision whose JSON mirror is pending gets a drain-only retry."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import pytest

import internal.owner_guard as og
from internal.council import daily_pick_engine as dpe
from internal.council import pick_scheduler as ps
from internal.council_ledger import tick as tick_mod
from internal.council_ledger.store import CouncilLedgerWriter
from internal.heavy_job_gate import heavy_job_slot
from internal.liveness import LivenessTracker
from tests.test_council_ledger_r4_1751 import _SN, _arm_ledger, _patch_long_tick

_DAY = "2026-12-20"
_NEXT = "2026-12-21"
_MIRRORED = "done:decision_mirrored"
_RETRY_S = ps.DAILY_PICK_RETRY_MINUTES * 60
_STALE_ROW = {
    "date": _DAY,
    "action": "HOLD",
    "pick": None,
    "hold_kind": "model",
    "build_started_at": f"{_DAY}T00:01:00Z",
}


def _pin_clock(monkeypatch, day: str) -> None:
    monkeypatch.setattr(dpe, "_today_str", lambda: day)
    monkeypatch.setattr("internal.council_ledger.outbox._utc_today", lambda: day)
    monkeypatch.setattr(tick_mod, "_now_iso", lambda: f"{day}T00:15:00Z")


class _Harness:
    def __init__(self, tmp_path, monkeypatch) -> None:
        self.paths, self.db = _arm_ledger(tmp_path, monkeypatch)
        _patch_long_tick(monkeypatch, _DAY)
        _pin_clock(monkeypatch, _DAY)
        self.scored = 0
        self.prewarmed = 0
        self.delays: list = []
        score = tick_mod.score_universe_pure

        def _score(*args, **kwargs):
            self.scored += 1
            return score(*args, **kwargs)

        def _prewarm() -> None:
            self.prewarmed += 1

        monkeypatch.setattr(tick_mod, "score_universe_pure", _score)
        monkeypatch.setattr(ps, "_prewarm_tmc_before_daily_snapshot", _prewarm)
        monkeypatch.setattr(ps, "_load_subnets_with_source", lambda: ([dict(_SN)], "taomarketcap"))
        monkeypatch.setattr(ps, "_market_context", lambda _s: {"tao_change_24h": 0.0})
        monkeypatch.setattr(ps, "_reconcile_judge_positions_for_tick", lambda _r: None)
        monkeypatch.setattr(ps, "_record_ab_benchmark", lambda *_a: None)
        monkeypatch.setattr(ps, "PICK_SCHEDULER_STATE_PATH", str(tmp_path / "sched.json"))
        monkeypatch.setattr(ps, "_seconds_until_daily_slot", lambda: 86_000.0)
        monkeypatch.setattr(ps, "schedule_in_seconds", lambda _id, _fn, d: self.delays.append(d))
        self.scheduler = ps.DailyPickScheduler()
        self.scheduler.liveness = LivenessTracker(
            name="test_daily_pick", interval_seconds=3600, persist=False
        )
        monkeypatch.setattr(ps, "_daily", self.scheduler)
        self._write = dpe.safe_write_json
        self._monkeypatch = monkeypatch

    def break_disk(self) -> None:
        def _fail(*_a, **_k):
            raise OSError("disk full")

        self._monkeypatch.setattr(dpe, "safe_write_json", _fail)

    def heal_disk(self) -> None:
        self._monkeypatch.setattr(dpe, "safe_write_json", self._write)

    def seed(self, row: dict) -> None:
        Path(self.paths["picks"]).write_text(json.dumps([row]), encoding="utf-8")

    def picks(self) -> list:
        return json.loads(Path(self.paths["picks"]).read_text(encoding="utf-8"))

    def sql(self, query: str) -> list:
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(query).fetchall()
        finally:
            conn.close()

    def mirror_state(self) -> list:
        return self.sql(
            "SELECT pick_date_utc, CASE WHEN done_at IS NULL THEN 0 ELSE last_error END "
            "FROM outbox_events "
            "WHERE kind = 'mirror_decision' ORDER BY pick_date_utc"
        )

    def build_rows(self) -> tuple:
        return (
            self.sql("SELECT COUNT(*) FROM build_attempts")[0][0],
            self.sql("SELECT COUNT(*) FROM builds")[0][0],
            self.sql("SELECT COUNT(*) FROM daily_decisions")[0][0],
        )

    def commit_with_failed_mirror(self) -> None:
        """A published decision in council.db whose daily_picks.json write failed."""
        self.seed(dict(_STALE_ROW))
        self.break_disk()
        tick_mod.run_daily_ledger_tick([dict(_SN)], {}, feed_source="taomarketcap")
        assert self.mirror_state() == [(_DAY, 0)]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    yield _Harness(tmp_path, monkeypatch)
    og.reset_owner_guard_for_tests()


def test_hold_after_terminal_drains_the_pending_mirror(harness):
    harness.commit_with_failed_mirror()
    harness.heal_disk()
    served = dpe.write_scheduler_hold("tick timed out")
    assert harness.mirror_state() == [(_DAY, _MIRRORED)]
    assert [r["action"] for r in harness.picks()] == ["long"]
    assert served["action"] == "long"


def test_stale_same_day_pick_with_pending_mirror_gets_a_drain_only_retry(harness):
    harness.seed(dict(_STALE_ROW))
    harness.break_disk()
    harness.scheduler._tick()
    assert harness.mirror_state() == [(_DAY, 0)]
    assert harness.delays == [_RETRY_S]

    harness.heal_disk()
    harness.scored = harness.prewarmed = 0
    rows = harness.build_rows()
    harness.scheduler._tick()

    assert (harness.scored, harness.prewarmed) == (0, 0)
    assert harness.build_rows() == rows
    assert harness.mirror_state() == [(_DAY, _MIRRORED)]
    assert [r["action"] for r in harness.picks()] == ["long"]
    assert harness.delays == [_RETRY_S, 86_000.0]


def test_errored_tick_still_mirrors_the_decision_it_committed(harness, monkeypatch):
    harness.seed(dict(_STALE_ROW))
    run = tick_mod.run_daily_ledger_tick

    def _commit_then_die(*args, **kwargs):
        harness.break_disk()
        run(*args, **kwargs)
        harness.heal_disk()
        raise RuntimeError("worker died after commit")

    monkeypatch.setattr(tick_mod, "run_daily_ledger_tick", _commit_then_die)
    result = harness.scheduler._tick()

    assert harness.mirror_state() == [(_DAY, _MIRRORED)]
    assert [r["action"] for r in harness.picks()] == ["long"]
    assert result.get("scheduler_hold") is not True
    assert "worker died after commit" in harness.scheduler.liveness.snapshot()["last_error"]


def test_retry_that_still_fails_stays_pending_without_a_new_build(harness):
    harness.commit_with_failed_mirror()
    rows = harness.build_rows()
    harness.scored = 0

    harness.scheduler._tick()

    assert harness.mirror_state() == [(_DAY, 0)]
    assert harness.build_rows() == rows
    assert (harness.scored, harness.prewarmed) == (0, 0)
    assert harness.delays == [_RETRY_S]


def test_write_owner_refusal_on_retry_keeps_retrying(harness, monkeypatch):
    harness.commit_with_failed_mirror()
    harness.heal_disk()
    for target in ("internal.owner_guard", "internal.council_ledger.store"):
        monkeypatch.setattr(f"{target}.owner_guard_reason", lambda: "write_owner_lock_not_held")

    harness.scheduler._tick()

    assert harness.mirror_state() == [(_DAY, 0)]
    assert harness.delays == [_RETRY_S]


def test_yesterdays_pending_mirror_does_not_block_today(harness, monkeypatch):
    harness.commit_with_failed_mirror()
    harness.heal_disk()
    _pin_clock(monkeypatch, _NEXT)
    _patch_long_tick(monkeypatch, _NEXT)

    harness.scheduler._tick()

    assert harness.mirror_state() == [(_DAY, "done:past_date_mirror_skipped"), (_NEXT, _MIRRORED)]
    assert [r["date"] for r in harness.picks()] == [_DAY, _NEXT]
    assert harness.delays == [86_000.0]


def test_failed_startup_drain_is_a_warning(harness, monkeypatch, caplog):
    def _boom(_writer):
        raise RuntimeError("council.db locked")

    monkeypatch.setattr("internal.council_ledger.outbox.drain_outbox_events", _boom)
    with caplog.at_level(logging.WARNING, logger=ps.logger.name):
        harness.scheduler.start()

    assert any("council.db locked" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("hold", ["scheduler_hold", "data_hold"])
def test_pending_hold_mirror_without_a_ready_row_is_rescored(harness, hold):
    harness.break_disk()
    if hold == "scheduler_hold":
        dpe.write_scheduler_hold("tick timed out")
    else:
        tick_mod.run_daily_ledger_tick([], {}, feed_source="taomarketcap")
    assert harness.mirror_state() == [(_DAY, 0)]
    harness.heal_disk()
    harness.scored = 0

    harness.scheduler._tick()

    assert harness.scored == 1
    assert [r["action"] for r in harness.picks()] == ["long"]
    assert harness.mirror_state() == [(_DAY, "done:superseded"), (_DAY, _MIRRORED)]


def test_pending_hold_mirror_with_a_ready_row_is_drain_only(harness):
    harness.break_disk()
    dpe.write_scheduler_hold("tick timed out")
    harness.heal_disk()
    harness.seed(dict(_STALE_ROW))
    harness.scored = 0

    harness.scheduler._tick()

    assert (harness.scored, harness.prewarmed) == (0, 0)
    assert harness.mirror_state() == [(_DAY, "done:hold_skipped_real_row")]
    assert harness.picks() == [_STALE_ROW]


def test_drain_only_retry_waits_for_the_heavy_job_slot(harness):
    harness.commit_with_failed_mirror()
    harness.heal_disk()

    with heavy_job_slot("other") as acquired:
        assert acquired
        result = harness.scheduler._tick()

    assert result["skipped"] == "heavy_job_busy"
    assert harness.mirror_state() == [(_DAY, 0)]


def test_drain_only_retry_after_utc_midnight_runs_a_full_tick(harness, monkeypatch):
    harness.commit_with_failed_mirror()
    harness.scheduler._tick()
    assert harness.delays == [_RETRY_S]
    harness.heal_disk()
    _pin_clock(monkeypatch, _NEXT)
    _patch_long_tick(monkeypatch, _NEXT)

    harness.scheduler._tick()

    assert [r["date"] for r in harness.picks()][-1] == _NEXT
    assert harness.delays == [_RETRY_S, 86_000.0]


def test_lagging_mirror_is_labelled_mirror_pending(harness):
    harness.break_disk()

    result = harness.scheduler._tick()

    assert harness.mirror_state() == [(_DAY, 0)]
    assert result["error"] == "today pick mirror pending"


def test_late_mirror_error_keeps_the_done_reason(harness):
    harness.commit_with_failed_mirror()
    harness.heal_disk()
    harness.scheduler._tick()
    [(event_id,)] = harness.sql("SELECT event_id FROM outbox_events WHERE kind = 'mirror_decision'")

    with CouncilLedgerWriter(harness.db) as writer:
        writer.mark_outbox_error(event_id, "late failure")

    assert harness.mirror_state() == [(_DAY, _MIRRORED)]


def test_drain_only_gate_falls_back_when_the_terminal_read_raises(harness, monkeypatch):
    harness.commit_with_failed_mirror()
    harness.heal_disk()
    Path(harness.paths["picks"]).write_text("[]", encoding="utf-8")
    calls = []

    def _boom(day):
        calls.append(day)
        raise RuntimeError("council.db locked")

    monkeypatch.setattr(dpe, "_terminal_pick_from_ledger", _boom)

    assert ps._today_drain_only() is False
    assert calls == [_DAY]
