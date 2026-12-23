"""Public readers serve today's ledger decision, not a stale daily_picks.json row."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import internal.owner_guard as og
from internal.conviction_alerts.evaluate import run_conviction_evaluation
from internal.council import daily_pick_engine as dpe
from internal.council import pick_selection_audit as audit
from internal.council_ledger import store as store_mod
from internal.council_ledger import tick as tick_mod
from internal.council_ledger.store import CouncilLedgerReader, CouncilLedgerWriter
from internal.letter.brain_letter import build_brain_letter
from internal.letter.generator import build_daily_letter, build_weekly_letter
from internal.learning.loop_health import build_learning_loop_health
from internal.learning.routes import _learning_health_degraded
from internal.ops.readiness import _daily_pick_summary
from internal.signals.alerts import AlertEngine
from tests.test_council_ledger_pr1751_readiness_drain import _DAY, _RETRY_S, _Harness
from tests.test_council_ledger_r4_1751 import _SN, _arm_ledger, _long_decision, _patch_long_tick
from tests.test_fail_closed_a_1729_publish_gate import published_row


def _today(offset_days: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=offset_days)).strftime("%Y-%m-%d")


def _old_long(day: str) -> dict:
    """A servable same-day LONG on SN7."""
    return {**published_row(), "date": day}


def _patch_publishable_tick(monkeypatch, day: str) -> None:
    decision = _long_decision(day)
    decision["audit"] = {"approved": True, "concerns": ["thin liquidity"]}
    decision["signal_impact"] = {**decision["signal_impact"], "net_direction": "bullish"}
    _patch_long_tick(monkeypatch, day)
    monkeypatch.setattr(tick_mod, "select_daily_decision_pure", lambda *_a, **_k: decision)


def _fail(*_a, **_k):
    raise OSError("disk full")


def _boom(*_a, **_k):
    raise RuntimeError("boom")


class _Ledger:
    """A ledger holding a newer SN19 LONG whose daily_picks.json write failed."""

    def __init__(
        self, tmp_path, monkeypatch, *, predictions_fail: bool = False, day: str | None = None, mirror: bool = False
    ) -> None:
        self.paths, self.db = _arm_ledger(tmp_path, monkeypatch)
        self.day = day or _today()
        if not mirror:
            self.seed(_old_long(self.day))
        _patch_publishable_tick(monkeypatch, self.day)
        with monkeypatch.context() as broken:
            if not mirror:
                broken.setattr(dpe, "safe_write_json", _fail)
            if predictions_fail:
                broken.setattr("internal.learning.predictions_store.mutate_predictions", _fail)
            tick_mod.run_daily_ledger_tick(
                [dict(_SN)], {}, feed_source="taomarketcap", as_of=f"{day}T00:15:00Z" if day else None
            )

    def seed(self, *rows: dict) -> None:
        Path(self.paths["picks"]).write_text(json.dumps(list(rows)), encoding="utf-8")

    def sql(self, query: str, args: tuple = ()) -> None:
        with contextlib.closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute(query, args)

    def retract_to_model_hold(self) -> None:
        with CouncilLedgerWriter(self.db) as writer:
            result = writer.retract_gate_recheck(
                pick_date_utc=self.day,
                successor_kind="model_hold",
                successor_netuid=None,
                successor_attempt_id="recheck",
                successor_prediction_id=None,
                as_of=f"{self.day}T01:00:00Z",
            )
        assert result.ok, result


@pytest.fixture(autouse=True)
def _release_owner():
    yield
    og.reset_owner_guard_for_tests()


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    return _Ledger(tmp_path, monkeypatch)


def _json_only(tmp_path, monkeypatch, *rows: dict) -> tuple[dict, str]:
    paths, db = _arm_ledger(tmp_path, monkeypatch)
    Path(paths["picks"]).write_text(json.dumps(list(rows)), encoding="utf-8")
    return paths, db


def _served() -> tuple:
    served = dpe.get_today_pick_readonly()
    pick = served.get("pick") or {}
    return (served["action"].upper(), (pick.get("subnet") or {}).get("netuid"))


def _health(ledger) -> dict:
    return build_learning_loop_health(
        daily_picks_path=ledger.paths["picks"], predictions_path=ledger.paths["predictions"]
    )


def _letter_netuids(ledger, date: str | None = None) -> list:
    letter = build_daily_letter(date=date or ledger.day, daily_picks_path=ledger.paths["picks"])
    return [p["summary"].split()[0] for p in letter["picks"]]


def test_pending_mirror_serves_newer_ledger_long_and_keeps_retry_state(tmp_path, monkeypatch):
    harness = _Harness(tmp_path, monkeypatch)
    _patch_publishable_tick(monkeypatch, _DAY)
    harness.seed(_old_long(_DAY))
    harness.break_disk()
    tick_mod.run_daily_ledger_tick([dict(_SN)], {}, feed_source="taomarketcap")
    harness.scheduler._tick()
    assert (harness.mirror_state(), harness.delays) == ([(_DAY, 0)], [_RETRY_S])
    assert _served() == ("LONG", 19)
    assert (harness.mirror_state(), harness.delays) == ([(_DAY, 0)], [_RETRY_S])


@pytest.mark.parametrize(
    "sql,needs_day",
    [
        ("INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind) VALUES (?, 99, 'test', 'retraction')", True),
        ("UPDATE decision_display_blobs SET payload_json = json_set(payload_json, '$.pick.final_confidence', 0.01)", False),
        ("DELETE FROM decision_display_blobs", False),
    ],
    ids=["retraction", "publish_gate_fail", "missing_blob"],
)
def test_retracted_or_unservable_ledger_is_an_unpersisted_hold(ledger, sql, needs_day):
    ledger.sql(sql, (ledger.day,) if needs_day else ())
    served = dpe.get_today_pick_readonly()
    assert (served["action"], served.get("pick"), served.get("persisted"), served.get("pending")) == (
        "HOLD", None, False, False
    )


@pytest.mark.parametrize("case", ["empty_db", "missing_db", "locked_db", "flag_off_no_db", "flag_off_with_ledger"])
def test_json_fallback_when_ledger_absent_locked_or_off(tmp_path, monkeypatch, case):
    db = None
    if case in ("empty_db", "missing_db", "flag_off_no_db"):
        _, db = _json_only(tmp_path, monkeypatch, _old_long(_today()))
        if case == "empty_db":
            with CouncilLedgerWriter(db):
                pass
    else:
        _Ledger(tmp_path, monkeypatch)
    if case.startswith("flag_off"):
        monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    elif case == "locked_db":
        def _locked(*_a, **_k):
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(CouncilLedgerReader, "get_day_snapshot", _locked)
    assert _served() == ("LONG", 7)
    if case in ("missing_db", "flag_off_no_db"):
        assert not Path(db).exists()


@pytest.mark.parametrize("kind", ["real_long", "data_hold"])
def test_scheduler_hold_precedence(tmp_path, monkeypatch, kind):
    row = _old_long(_today()) if kind == "real_long" else {"date": _today(), "action": "HOLD", "pick": None, "hold_kind": "data"}
    _, db = _json_only(tmp_path, monkeypatch, row)
    with CouncilLedgerWriter(db) as writer:
        writer.record_scheduler_hold(pick_date_utc=_today(), reason="tick timed out")
    if kind == "real_long":
        assert _served() == ("LONG", 7)
    else:
        served = dpe.get_today_pick_readonly()
        assert (served.get("scheduler_hold"), served.get("reason")) == (True, "tick timed out")


# The writer refuses a hold once a terminal exists, so seed the row directly.
@pytest.mark.parametrize("kind", ["scheduler_hold", "data_hold"])
def test_hold_over_a_published_long_serves_the_ledger_long(ledger, kind):
    ledger.sql(
        "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind) "
        "VALUES (?, 99, 'test', ?)",
        (ledger.day, kind),
    )
    assert _served() == ("LONG", 19)


@pytest.mark.parametrize(
    "day_offset,seed_json,pass_date",
    [(0, True, True), (-1, True, False), (-1, False, False)],
    ids=["explicit_today", "default_yesterday_stale_json", "default_yesterday_no_json"],
)
def test_daily_letter_serves_ledger_pick(tmp_path, monkeypatch, day_offset, seed_json, pass_date):
    day = _today(day_offset)
    ledger = _Ledger(tmp_path, monkeypatch, day=day if day_offset else None)
    if not seed_json:
        ledger.seed()
    letter = build_daily_letter(date=day if pass_date else None, daily_picks_path=ledger.paths["picks"])
    assert [p["summary"] for p in letter["picks"]] == ["SN19 SN19"]


def test_flag_off_daily_letter_keeps_every_same_day_row(tmp_path, monkeypatch):
    older = {"date": _today(), "action": "HOLD", "pick": None, "reason": "first run held"}
    paths, db = _json_only(tmp_path, monkeypatch, older, _old_long(_today()))
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    letter = build_daily_letter(date=_today(), daily_picks_path=paths["picks"])
    assert [(p["action"], p["reason"]) for p in letter["picks"]] == [("HOLD", "first run held"), ("long", None)]
    assert letter["stats"]["pick_count"] == 2
    assert not Path(db).exists()


def test_daily_letter_preserves_earlier_same_day_and_prior_day_json(ledger):
    earlier = {**_old_long(ledger.day), "timestamp_utc": f"{ledger.day}T00:00:01Z"}
    ledger.seed(earlier, dpe.get_today_pick_readonly())
    assert _letter_netuids(ledger) == ["SN7", "SN19"]
    ledger.seed(_old_long("2020-01-01"))
    assert _letter_netuids(ledger, date="2020-01-01") == ["SN7"]


@pytest.mark.parametrize(
    "ledger_offset,json_day,expected_netuid,expected_offset",
    [(0, "2020-01-01", 19, 0), (-1, None, 19, -1), (-1, "2020-01-01", 19, -1), (-1, "today", 7, 0)],
    ids=["today_ledger_over_old_json", "yesterday_stale_json", "yesterday_old_json", "newer_json_wins"],
)
def test_weekly_letter_ledger_and_date_precedence(
    tmp_path, monkeypatch, ledger_offset, json_day, expected_netuid, expected_offset
):
    day = _today(ledger_offset)
    ledger = _Ledger(tmp_path, monkeypatch, day=day if ledger_offset else None)
    ledger.seed(_old_long(_today() if json_day == "today" else (json_day or day)))
    top = build_weekly_letter(daily_picks_path=ledger.paths["picks"])["top_pick"]
    assert (top.get("netuid"), top.get("date")) == (expected_netuid, _today(expected_offset))


def test_brain_letter_degraded_health_and_readiness_use_the_ledger(ledger):
    brain = build_brain_letter()["pick"]
    assert (brain["action"], brain["netuid"]) == ("LONG", 19)
    assert _learning_health_degraded(source="timeout")["daily_pick"]["pick_netuid"] == 19
    summary = _daily_pick_summary()
    assert (summary["action"], summary.get("pick_netuid")) == ("LONG", 19)


@pytest.mark.parametrize("mode,expected_gap", [("pending", False), ("dead_letter", True), ("check_error", True)])
def test_learning_health_prediction_mirror_gap(tmp_path, monkeypatch, mode, expected_gap):
    ledger = _Ledger(tmp_path, monkeypatch, predictions_fail=True)
    if mode == "dead_letter":
        ledger.sql("UPDATE outbox_events SET done_at = created_at, last_error = 'dead_letter:test'")
    elif mode == "check_error":
        monkeypatch.setattr(CouncilLedgerReader, "has_pending_prediction_mirror", _boom)
    health = _health(ledger)
    assert (health["daily_pick"]["pick_netuid"], health["ledger"]["required"], health["ledger"]["gap"], health["ledger"]["netuid"]) == (
        19, True, expected_gap, 19
    )


@pytest.mark.parametrize(
    "ages_min,expected_gap",
    [([5], False), ([60], True), ([None], True), ([60, 1], True), ([1, None], True)],
    ids=["fresh", "stuck", "unparseable", "stuck_behind_fresh", "unparseable_behind_fresh"],
)
def test_learning_health_stuck_prediction_mirror_is_a_gap(tmp_path, monkeypatch, ages_min, expected_gap):
    ledger = _Ledger(tmp_path, monkeypatch, predictions_fail=True)
    stamps = [
        "not-a-time" if age is None
        else (datetime.now(timezone.utc) - timedelta(minutes=age)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for age in ages_min
    ]
    where = "WHERE kind = 'mirror_prediction_primary'"
    for n in range(1, len(stamps)):
        ledger.sql(
            "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at) "
            f"SELECT 'extra-{n}', pick_date_utc, kind, payload_json, created_at FROM outbox_events {where} LIMIT 1"
        )
    ledger.sql(f"UPDATE outbox_events SET created_at = ? {where} AND event_id NOT LIKE 'extra-%'", (stamps[0],))
    for n, stamp in enumerate(stamps[1:], 1):
        ledger.sql("UPDATE outbox_events SET created_at = ? WHERE event_id = ?", (stamp, f"extra-{n}"))
    health = _health(ledger)["ledger"]
    assert (health["required"], health["present"], health["gap"]) == (True, False, expected_gap)


@pytest.mark.parametrize("fault", ["permission_denied", "confidence_overflow", "snapshot_error"])
def test_unreadable_or_errored_ledger_falls_back_to_json(ledger, monkeypatch, fault):
    if fault == "permission_denied":
        real = Path.is_file
        def _deny(self):
            if self.name == "council.db":
                raise PermissionError(13, "Permission denied", str(self))
            return real(self)
        monkeypatch.setattr(Path, "is_file", _deny)
        assert _health(ledger)["daily_pick"]["pick_netuid"] == 7
    elif fault == "confidence_overflow":
        with contextlib.closing(sqlite3.connect(ledger.db)) as conn:
            (raw,) = conn.execute("SELECT payload_json FROM decision_display_blobs").fetchone()
        blob = json.loads(raw)
        blob["pick"]["final_confidence"] = 10**400
        ledger.sql("UPDATE decision_display_blobs SET payload_json = ?", (json.dumps(blob),))
    else:
        monkeypatch.setattr(CouncilLedgerReader, "get_day_snapshot", _boom)
    assert _letter_netuids(ledger) == ["SN7"]


def test_model_hold_retraction_stays_a_hold_when_a_lock_lands_mid_read(ledger, monkeypatch):
    ledger.retract_to_model_hold()
    connect = store_mod._connect_reader
    opened: list = []
    locks: list = []

    def connect_after_lock(path):
        if opened and not locks:
            lock = sqlite3.connect(ledger.db, timeout=0, isolation_level=None)
            lock.execute("PRAGMA locking_mode=EXCLUSIVE")
            lock.execute("BEGIN EXCLUSIVE")
            lock.execute("PRAGMA user_version=1")
            lock.execute("COMMIT")
            locks.append(lock)
        conn = connect(path)
        opened.append(conn)
        return conn

    monkeypatch.setattr(store_mod, "_connect_reader", connect_after_lock)
    try:
        assert _served() == ("HOLD", None)
        # A dead hook would leave the read unexercised.
        assert opened
    finally:
        for lock in locks:
            lock.close()


def test_write_committed_mid_read_does_not_mix_ledger_states(ledger, monkeypatch):
    # State A serves LONG SN19. State B, after the retraction, is the unpersisted HOLD.
    ledger.sql(
        "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind) "
        "VALUES (?, 99, 'held', 'data_hold')",
        (ledger.day,),
    )
    connect = store_mod._connect_reader
    fired: list = []
    landed: list = []

    def retract() -> None:
        conn = sqlite3.connect(ledger.db)
        try:
            with conn:
                conn.execute(
                    "UPDATE daily_decisions SET retracted_at = ? WHERE kind = 'published_long'",
                    (f"{ledger.day}T01:00:00Z",),
                )
                conn.execute(
                    "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind) "
                    "VALUES (?, 100, 'gone', 'retraction')",
                    (ledger.day,),
                )
            landed.append(True)
        finally:
            conn.close()

    def before_statement(sql: str) -> None:
        # Fire before the second terminal query: the one inside _served_view, after the
        # snapshot has already read the decision and the terminal from state A.
        if "'published_long', 'model_hold'" in sql:
            fired.append(True)
            if len(fired) == 2:
                retract()

    def traced_connect(path):
        conn = connect(path)
        conn.set_trace_callback(before_statement)
        return conn

    monkeypatch.setattr(store_mod, "_connect_reader", traced_connect)
    served = dpe.get_today_pick_readonly()

    # sqlite swallows callback errors, so prove the write happened.
    assert landed
    netuid = ((served.get("pick") or {}).get("subnet") or {}).get("netuid")
    assert (served["action"].upper(), netuid, served["persisted"]) in [
        ("LONG", 19, True),
        ("HOLD", None, False),
    ]


@pytest.mark.parametrize("mode,expected", [("newer_long", [19]), ("retracted", []), ("no_json_row", [19])])
def test_conviction_alerts_follow_ledger(ledger, tmp_path, monkeypatch, mode, expected):
    if mode == "retracted":
        ledger.retract_to_model_hold()
    elif mode == "no_json_row":
        ledger.seed()
    alerts, subs = tmp_path / "alerts.json", tmp_path / "subscriptions.json"
    alerts.write_text('{"alerts": []}', encoding="utf-8")
    subs.write_text('{"webhooks": []}', encoding="utf-8")
    for k, v in {
        "CONVICTION_ALERTS_ENABLED": "on",
        "CONVICTION_ALERT_MIN": "50",
        "ALERTS_PATH": str(alerts),
        "ALERT_SUBSCRIPTIONS_PATH": str(subs),
        "SOUL_MAP_PATH": str(tmp_path / "no_soul_map.json"),
        "PREDICTIONS_PATH": ledger.paths["predictions"],
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CONVICTION_ALERT_DELIVERY", raising=False)
    result = run_conviction_evaluation(AlertEngine(alerts_path=str(alerts), subscriptions_path=str(subs)))
    assert [a["details"]["netuid"] for a in result["created"] if a["details"].get("source") == "daily_pick"] == expected


def _stub_oracle(monkeypatch) -> None:
    def oracle(_subnets, _ctx, policy):
        return {"policy": policy, "pick": {"netuid": 40, "name": "SN40", "final_confidence": 0.9}}

    monkeypatch.setattr(audit, "oracle_for_policy", oracle)


def test_audit_of_a_mirrored_pick_matches_the_json_row(tmp_path, monkeypatch):
    ledger = _Ledger(tmp_path, monkeypatch, mirror=True)
    assert json.loads(Path(ledger.paths["picks"]).read_text(encoding="utf-8"))
    _stub_oracle(monkeypatch)
    with_ledger = audit.run_audit_for_date([], {}, ledger.day, save=False)
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    json_only = audit.run_audit_for_date([], {}, ledger.day, save=False)
    assert (json_only["published_netuid"], json_only["published"]["total_score"]) == (19, 70.0)
    assert json_only["published"]["audit_concerns"] == ["thin liquidity"]
    assert (with_ledger["published_netuid"], with_ledger["published"]) == (
        json_only["published_netuid"],
        json_only["published"],
    )


def test_audit_treats_a_ledger_long_failing_the_publish_gate_as_a_hold(tmp_path, monkeypatch):
    ledger = _Ledger(tmp_path, monkeypatch, mirror=True)
    ledger.sql(
        "UPDATE decision_display_blobs SET payload_json = json_set(payload_json, '$.pick.final_confidence', 0.01)"
    )
    _stub_oracle(monkeypatch)
    assert audit.run_audit_for_date([], {}, ledger.day, save=False)["action"] == "HOLD"


def test_audit_of_a_retracted_pick_is_no_pick(ledger, monkeypatch):
    ledger.sql(
        "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind) "
        "VALUES (?, 99, 'test', 'retraction')",
        (ledger.day,),
    )
    _stub_oracle(monkeypatch)

    payload = audit.run_audit_for_date([], {}, ledger.day, save=False)

    assert (payload["status"], payload["verdict"], payload["category"]) == ("no_pick", "SKIP", "no_row")
