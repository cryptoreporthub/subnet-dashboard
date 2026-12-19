"""PR-C1 kill switch + scheduler wiring smoke (issue #1743: 25, 25b)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def test_commit_allows_outbox_drain_only_on_success_or_refused_terminal(monkeypatch):
    import internal.owner_guard as og

    from internal.council_ledger.tick import _commit_allows_outbox_drain
    from internal.council_ledger.types import CommitBuildResult

    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    og.reset_owner_guard_for_tests()
    assert og.try_acquire_write_owner_lock()[0]

    assert _commit_allows_outbox_drain(CommitBuildResult(ok=True, outcome="committed"))
    assert _commit_allows_outbox_drain(
        CommitBuildResult(ok=False, outcome="refused_terminal")
    )
    assert not _commit_allows_outbox_drain(
        CommitBuildResult(ok=False, outcome="cancelled")
    )
    assert not _commit_allows_outbox_drain(
        CommitBuildResult(ok=False, outcome="error", error="owner_guard_lost")
    )


def test_drain_ledger_outbox_skips_when_commit_cancelled(monkeypatch):
    from internal.council_ledger.tick import _drain_ledger_outbox
    from internal.council_ledger.types import CommitBuildResult

    calls: list[int] = []
    monkeypatch.setattr(
        "internal.council_ledger.tick.drain_outbox_events",
        lambda *_a, **_k: calls.append(1) or {"pending": 0},
    )
    _drain_ledger_outbox(
        object(),
        "2027-03-01",
        CommitBuildResult(ok=False, outcome="cancelled"),
    )
    assert calls == []


def test_kill_switch_off_restores_legacy(monkeypatch, tmp_path):
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    from internal.council_ledger.paths import council_ledger_enabled

    assert council_ledger_enabled() is False
    db = tmp_path / "council.db"
    assert not db.exists()


def test_untradable_only_subnets_commit_data_hold(tmp_path, monkeypatch):
    import internal.owner_guard as og
    import sqlite3

    from internal.council_ledger.tick import run_daily_ledger_tick

    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    assert og.try_acquire_write_owner_lock()[0]

    day = "2027-02-01"
    run_daily_ledger_tick(
        [{"netuid": 0, "name": "root", "price": 1.0, "volume": 0.0}],
        {"tao_change_24h": 0.0},
        feed_source="taomarketcap",
        as_of=f"{day}T00:15:00Z",
    )
    kind = sqlite3.connect(tmp_path / "council.db").execute(
        "SELECT kind FROM daily_decisions WHERE pick_date_utc = ?",
        (day,),
    ).fetchone()[0]
    assert kind == "data_hold"
    og.reset_owner_guard_for_tests()


def test_hold_with_live_feed_keeps_candidate_in_row():
    from internal.council_ledger.tick import _daily_pick_row

    pure = {"action": "HOLD", "subnet": {"netuid": 3}, "confidence": 0.5}
    row = _daily_pick_row(
        pick_date="2027-02-02",
        started="2027-02-02T00:00:00Z",
        action="HOLD",
        pure_pick=pure,
        market_context={},
        feed_source="taomarketcap",
        hold_kind="model",
    )
    assert row["candidate"] == pure
    assert row["pick"] is None


def test_hold_tick_mirrors_candidate_to_daily_json(tmp_path, monkeypatch):
    import internal.owner_guard as og
    from internal.council_ledger import tick as tick_mod
    from internal.council_ledger.tick import run_daily_ledger_tick

    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    assert og.try_acquire_write_owner_lock()[0]

    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    picks = Path(paths["picks"])

    pure_decision = {
        "action": "HOLD",
        "subnet": {"netuid": 3, "name": "sn3"},
        "confidence": 0.5,
        "blockers": ["confidence_below_gate"],
    }
    subnet = {
        "netuid": 3,
        "name": "sn3",
        "price": 1.0,
        "volume": 1e6,
        "change_24h": 1.0,
    }

    def fake_score(_snapshot, is_cancelled=None):
        return [
            {
                "netuid": 3,
                "total_score": 0.5,
                "is_tradable": True,
                "expert_contributions": {"active_signals": []},
                "signal_impact": {},
            }
        ]

    monkeypatch.setattr(tick_mod, "score_universe_pure", fake_score)
    monkeypatch.setattr(
        tick_mod, "select_daily_decision_pure", lambda *_a, **_k: pure_decision
    )

    from datetime import datetime, timezone

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    run_daily_ledger_tick(
        [subnet],
        {"tao_change_24h": 0},
        feed_source="taomarketcap",
        as_of=f"{day}T00:15:00Z",
    )

    data = json.loads(picks.read_text())
    assert len(data) == 1
    assert data[0]["candidate"]["subnet"]["netuid"] == 3
    og.reset_owner_guard_for_tests()


def test_empty_subnet_refused_terminal_reloads_daily_json(tmp_path, monkeypatch):
    import internal.owner_guard as og
    from datetime import datetime, timezone

    from internal.council_ledger.store import CouncilLedgerWriter
    from internal.council_ledger.tick import run_daily_ledger_tick

    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    assert og.try_acquire_write_owner_lock()[0]

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    served = {"date": day, "action": "LONG", "pick": {"netuid": 7}}
    from tests.council_ledger_test_isolation import isolate_ledger_data_paths

    paths = isolate_ledger_data_paths(tmp_path, monkeypatch)
    picks = Path(paths["picks"])
    picks.write_text(json.dumps([served]), encoding="utf-8")

    w = CouncilLedgerWriter(str(tmp_path / "council.db"))
    w.commit_daily_build(
        attempt_id="term1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=7,
        prediction_id="pred-term1",
        scored_rows=[{"netuid": 7, "total_score": 1.0, "is_tradable": True}],
    )
    w.close()

    payload = run_daily_ledger_tick([], {}, as_of=f"{day}T01:00:00Z")
    assert payload == served
    og.reset_owner_guard_for_tests()


def test_pick_score_cache_untouched_when_ledger_on(monkeypatch, tmp_path):
    from internal.council import daily_pick, pick_score_cache

    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "on")
    cache_path = tmp_path / "pick_score_cache.json"
    latency_path = tmp_path / "pick_score_latency.jsonl"
    monkeypatch.setattr(pick_score_cache, "CACHE_PATH", str(cache_path))
    monkeypatch.setattr(daily_pick, "LATENCY_PATH", str(latency_path))

    calls = {"cache": 0}

    def _boom(*_a, **_k):
        calls["cache"] += 1
        raise AssertionError("pick_score_cache must not run when ledger on")

    monkeypatch.setattr(pick_score_cache, "begin_session", _boom)
    daily_pick._log_score_latency([], "run-test")
    assert calls["cache"] == 0
    assert not latency_path.exists()