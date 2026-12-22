"""Public readers serve today's ledger decision, not a stale daily_picks.json row."""

from __future__ import annotations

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


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _old_long(day: str) -> dict:
    """A servable same-day LONG on SN7."""
    return {**published_row(), "date": day}


def _yesterday() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")


def _patch_publishable_tick(monkeypatch, day: str) -> None:
    decision = _long_decision(day)
    decision["audit"] = {"approved": True, "concerns": ["thin liquidity"]}
    decision["signal_impact"] = {**decision["signal_impact"], "net_direction": "bullish"}
    _patch_long_tick(monkeypatch, day)
    monkeypatch.setattr(tick_mod, "select_daily_decision_pure", lambda *_a, **_k: decision)


def _fail(*_a, **_k):
    raise OSError("disk full")


class _Ledger:
    """A ledger holding a newer SN19 LONG whose daily_picks.json write failed."""

    def __init__(
        self, tmp_path, monkeypatch, *, predictions_fail: bool = False, day: str | None = None
    ) -> None:
        self.paths, self.db = _arm_ledger(tmp_path, monkeypatch)
        self.day = day or _today()
        self.seed(_old_long(self.day))
        _patch_publishable_tick(monkeypatch, self.day)
        with monkeypatch.context() as broken:
            broken.setattr(dpe, "safe_write_json", _fail)
            if predictions_fail:
                broken.setattr("internal.learning.predictions_store.mutate_predictions", _fail)
            tick_mod.run_daily_ledger_tick(
                [dict(_SN)],
                {},
                feed_source="taomarketcap",
                as_of=f"{day}T00:15:00Z" if day else None,
            )

    def seed(self, *rows: dict) -> None:
        Path(self.paths["picks"]).write_text(json.dumps(list(rows)), encoding="utf-8")

    def sql(self, query: str, args: tuple = ()) -> None:
        conn = sqlite3.connect(self.db)
        try:
            conn.execute(query, args)
            conn.commit()
        finally:
            conn.close()


@pytest.fixture(autouse=True)
def _release_owner():
    yield
    og.reset_owner_guard_for_tests()


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    return _Ledger(tmp_path, monkeypatch)


def _json_only(tmp_path, monkeypatch, row: dict) -> str:
    paths, db = _arm_ledger(tmp_path, monkeypatch)
    Path(paths["picks"]).write_text(json.dumps([row]), encoding="utf-8")
    return db


def _served() -> tuple:
    served = dpe.get_today_pick_readonly()
    pick = served.get("pick") or {}
    return (served["action"].upper(), (pick.get("subnet") or {}).get("netuid"))


def _assert_unpersisted_hold() -> None:
    served = dpe.get_today_pick_readonly()
    assert (served["action"], served.get("pick"), served.get("persisted"), served.get("pending")) == (
        "HOLD",
        None,
        False,
        False,
    )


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


def test_retraction_is_a_hold_not_the_old_json_long(ledger):
    ledger.sql(
        "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind) "
        "VALUES (?, 99, 'test', 'retraction')",
        (ledger.day,),
    )
    _assert_unpersisted_hold()


def test_no_ledger_decision_today_serves_json(tmp_path, monkeypatch):
    db = _json_only(tmp_path, monkeypatch, _old_long(_today()))
    with CouncilLedgerWriter(db):
        pass
    assert _served() == ("LONG", 7)


def test_missing_db_serves_json_without_creating_it(tmp_path, monkeypatch):
    db = _json_only(tmp_path, monkeypatch, _old_long(_today()))
    assert _served() == ("LONG", 7)
    assert not Path(db).exists()


def test_locked_db_serves_json(ledger, monkeypatch):
    def _locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(CouncilLedgerReader, "get_day_snapshot", _locked)
    assert _served() == ("LONG", 7)


def test_flag_off_serves_json_and_never_creates_db(tmp_path, monkeypatch):
    db = _json_only(tmp_path, monkeypatch, _old_long(_today()))
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    assert _served() == ("LONG", 7)
    assert not Path(db).exists()


def test_flag_off_ignores_a_newer_ledger_row(ledger, monkeypatch):
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    assert _served() == ("LONG", 7)


def test_ledger_long_failing_publish_gate_is_a_hold(ledger):
    ledger.sql(
        "UPDATE decision_display_blobs SET payload_json = "
        "json_set(payload_json, '$.pick.final_confidence', 0.01)"
    )
    _assert_unpersisted_hold()


def test_ledger_long_without_display_blob_is_a_hold(ledger):
    ledger.sql("DELETE FROM decision_display_blobs")
    _assert_unpersisted_hold()


def _scheduler_hold_day(tmp_path, monkeypatch, row: dict) -> None:
    db = _json_only(tmp_path, monkeypatch, row)
    with CouncilLedgerWriter(db) as writer:
        writer.record_scheduler_hold(pick_date_utc=_today(), reason="tick timed out")


def test_scheduler_hold_keeps_a_real_json_row(tmp_path, monkeypatch):
    _scheduler_hold_day(tmp_path, monkeypatch, _old_long(_today()))
    assert _served() == ("LONG", 7)


def test_scheduler_hold_replaces_a_data_hold_row(tmp_path, monkeypatch):
    data_hold = {"date": _today(), "action": "HOLD", "pick": None, "hold_kind": "data"}
    _scheduler_hold_day(tmp_path, monkeypatch, data_hold)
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


def test_daily_letter_for_today_uses_the_ledger(ledger):
    letter = build_daily_letter(date=ledger.day, daily_picks_path=ledger.paths["picks"])
    assert [p["summary"] for p in letter["picks"]] == ["SN19 SN19"]


def test_flag_off_daily_letter_keeps_every_same_day_row(tmp_path, monkeypatch):
    older = {"date": _today(), "action": "HOLD", "pick": None, "reason": "first run held"}
    db = _json_only(tmp_path, monkeypatch, older)
    picks = tmp_path / "two_rows.json"
    picks.write_text(json.dumps([older, _old_long(_today())]), encoding="utf-8")
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")

    letter = build_daily_letter(date=_today(), daily_picks_path=str(picks))

    assert [(p["action"], p["reason"]) for p in letter["picks"]] == [
        ("HOLD", "first run held"),
        ("long", None),
    ]
    assert letter["stats"]["pick_count"] == 2
    assert not Path(db).exists()


def test_daily_letter_keeps_the_earlier_row_once_the_ledger_pick_is_mirrored(ledger):
    earlier = {**_old_long(ledger.day), "timestamp_utc": f"{ledger.day}T00:00:01Z"}
    mirrored = dpe.get_today_pick_readonly()
    Path(ledger.paths["picks"]).write_text(json.dumps([earlier, mirrored]), encoding="utf-8")

    assert _letter_netuids(ledger) == ["SN7", "SN19"]


def test_daily_letter_for_an_earlier_day_keeps_json(ledger):
    ledger.seed(_old_long("2020-01-01"))
    letter = build_daily_letter(date="2020-01-01", daily_picks_path=ledger.paths["picks"])
    assert [p["summary"].split()[0] for p in letter["picks"]] == ["SN7"]


def test_weekly_letter_uses_the_ledger_over_yesterdays_row(ledger):
    ledger.seed(_old_long("2020-01-01"))
    top = build_weekly_letter(daily_picks_path=ledger.paths["picks"])["top_pick"]
    assert (top.get("netuid"), top.get("date")) == (19, ledger.day)


def test_brain_letter_uses_the_ledger(ledger):
    pick = build_brain_letter()["pick"]
    assert (pick["action"], pick["netuid"]) == ("LONG", 19)


def _health(ledger) -> dict:
    return build_learning_loop_health(
        daily_picks_path=ledger.paths["picks"], predictions_path=ledger.paths["predictions"]
    )


def test_learning_health_pending_mirror_is_not_a_ledger_gap(tmp_path, monkeypatch):
    ledger = _Ledger(tmp_path, monkeypatch, predictions_fail=True)
    health = _health(ledger)
    assert health["daily_pick"]["pick_netuid"] == 19
    assert (health["ledger"]["required"], health["ledger"]["gap"]) == (True, False)


def test_learning_health_reports_a_gap_once_the_mirror_is_no_longer_pending(tmp_path, monkeypatch):
    ledger = _Ledger(tmp_path, monkeypatch, predictions_fail=True)
    ledger.sql("UPDATE outbox_events SET done_at = created_at, last_error = 'dead_letter:test'")
    health = _health(ledger)
    assert (health["ledger"]["gap"], health["ledger"]["netuid"]) == (True, 19)


def test_degraded_learning_health_uses_the_ledger(ledger):
    assert _learning_health_degraded(source="timeout")["daily_pick"]["pick_netuid"] == 19


def test_ops_readiness_uses_the_ledger(ledger):
    summary = _daily_pick_summary()
    assert (summary["action"], summary.get("pick_netuid")) == ("LONG", 19)


def _deny_ledger_file_check(monkeypatch) -> None:
    real = Path.is_file

    def is_file(self):
        if self.name == "council.db":
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "is_file", is_file)


def _letter_netuids(ledger) -> list:
    letter = build_daily_letter(date=ledger.day, daily_picks_path=ledger.paths["picks"])
    return [p["summary"].split()[0] for p in letter["picks"]]


def test_daily_letter_serves_json_when_the_ledger_file_is_not_readable(ledger, monkeypatch):
    _deny_ledger_file_check(monkeypatch)
    assert _letter_netuids(ledger) == ["SN7"]


def test_daily_letter_serves_json_when_a_ledger_confidence_overflows(ledger):
    conn = sqlite3.connect(ledger.db)
    try:
        (raw,) = conn.execute("SELECT payload_json FROM decision_display_blobs").fetchone()
    finally:
        conn.close()
    blob = json.loads(raw)
    blob["pick"]["final_confidence"] = 10**400
    ledger.sql("UPDATE decision_display_blobs SET payload_json = ?", (json.dumps(blob),))

    assert _letter_netuids(ledger) == ["SN7"]


def test_learning_health_survives_an_unreadable_ledger_file(ledger, monkeypatch):
    _deny_ledger_file_check(monkeypatch)
    assert _health(ledger)["daily_pick"]["pick_netuid"] == 7


def _boom(*_a, **_k):
    raise RuntimeError("boom")


def test_daily_letter_serves_json_when_the_ledger_read_raises_anything(ledger, monkeypatch):
    monkeypatch.setattr(CouncilLedgerReader, "get_day_snapshot", _boom)
    assert _letter_netuids(ledger) == ["SN7"]


def test_learning_health_survives_any_mirror_check_error(tmp_path, monkeypatch):
    ledger = _Ledger(tmp_path, monkeypatch, predictions_fail=True)
    monkeypatch.setattr(CouncilLedgerReader, "has_pending_prediction_mirror", _boom)
    health = _health(ledger)
    assert (health["ledger"]["gap"], health["ledger"]["netuid"]) == (True, 19)


@pytest.mark.parametrize("stale_row", [True, False], ids=["stale_json_row", "no_json_row"])
def test_default_daily_letter_serves_yesterdays_ledger_pick(tmp_path, monkeypatch, stale_row):
    day = _yesterday()
    ledger = _Ledger(tmp_path, monkeypatch, day=day)
    ledger.seed(*([_old_long(day)] if stale_row else []))

    letter = build_daily_letter(daily_picks_path=ledger.paths["picks"])

    assert [p["summary"] for p in letter["picks"]] == ["SN19 SN19"]


@pytest.mark.parametrize(
    "json_day", [None, "2020-01-01"], ids=["stale_row_that_day", "no_row_that_day"]
)
def test_weekly_letter_serves_yesterdays_ledger_pick(tmp_path, monkeypatch, json_day):
    day = _yesterday()
    ledger = _Ledger(tmp_path, monkeypatch, day=day)
    ledger.seed(_old_long(json_day or day))

    top = build_weekly_letter(daily_picks_path=ledger.paths["picks"])["top_pick"]

    assert (top.get("netuid"), top.get("date")) == (19, day)


def test_weekly_letter_keeps_a_json_row_newer_than_the_ledger(tmp_path, monkeypatch):
    ledger = _Ledger(tmp_path, monkeypatch, day=_yesterday())
    ledger.seed(_old_long(_today()))

    top = build_weekly_letter(daily_picks_path=ledger.paths["picks"])["top_pick"]

    assert (top.get("netuid"), top.get("date")) == (7, _today())


def _retract_to_model_hold(ledger) -> None:
    with CouncilLedgerWriter(ledger.db) as writer:
        result = writer.retract_gate_recheck(
            pick_date_utc=ledger.day,
            successor_kind="model_hold",
            successor_netuid=None,
            successor_attempt_id="recheck",
            successor_prediction_id=None,
            as_of=f"{ledger.day}T01:00:00Z",
        )
    assert result.ok, result


def test_model_hold_retraction_stays_a_hold_when_a_lock_lands_mid_read(ledger, monkeypatch):
    _retract_to_model_hold(ledger)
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


def _daily_pick_alert_netuids(ledger, tmp_path, monkeypatch) -> list:
    alerts = tmp_path / "alerts.json"
    subscriptions = tmp_path / "subscriptions.json"
    alerts.write_text(json.dumps({"alerts": []}), encoding="utf-8")
    subscriptions.write_text(json.dumps({"webhooks": []}), encoding="utf-8")
    monkeypatch.setenv("CONVICTION_ALERTS_ENABLED", "on")
    monkeypatch.setenv("CONVICTION_ALERT_MIN", "50")
    monkeypatch.delenv("CONVICTION_ALERT_DELIVERY", raising=False)
    monkeypatch.setenv("ALERTS_PATH", str(alerts))
    monkeypatch.setenv("ALERT_SUBSCRIPTIONS_PATH", str(subscriptions))
    monkeypatch.setenv("SOUL_MAP_PATH", str(tmp_path / "no_soul_map.json"))
    monkeypatch.setenv("PREDICTIONS_PATH", ledger.paths["predictions"])
    engine = AlertEngine(alerts_path=str(alerts), subscriptions_path=str(subscriptions))
    result = run_conviction_evaluation(engine)
    return [
        a["details"]["netuid"]
        for a in result["created"]
        if a["details"].get("source") == "daily_pick"
    ]


def test_alerts_follow_a_newer_ledger_pick(ledger, tmp_path, monkeypatch):
    assert _daily_pick_alert_netuids(ledger, tmp_path, monkeypatch) == [19]


def test_alerts_drop_a_retracted_pick(ledger, tmp_path, monkeypatch):
    _retract_to_model_hold(ledger)
    assert _daily_pick_alert_netuids(ledger, tmp_path, monkeypatch) == []


def test_alerts_see_a_ledger_long_with_no_json_row(ledger, tmp_path, monkeypatch):
    ledger.seed()
    assert _daily_pick_alert_netuids(ledger, tmp_path, monkeypatch) == [19]


def _stub_oracle(monkeypatch) -> None:
    def oracle(_subnets, _ctx, policy):
        return {"policy": policy, "pick": {"netuid": 40, "name": "SN40", "final_confidence": 0.9}}

    monkeypatch.setattr(audit, "oracle_for_policy", oracle)


def test_audit_of_a_mirrored_pick_matches_the_json_row(tmp_path, monkeypatch):
    paths, _db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_publishable_tick(monkeypatch, day)
    tick_mod.run_daily_ledger_tick([dict(_SN)], {}, feed_source="taomarketcap")
    assert json.loads(Path(paths["picks"]).read_text(encoding="utf-8"))
    _stub_oracle(monkeypatch)

    with_ledger = audit.run_audit_for_date([], {}, day, save=False)
    monkeypatch.setenv("COUNCIL_LEDGER_ENABLED", "off")
    json_only = audit.run_audit_for_date([], {}, day, save=False)

    assert (json_only["published_netuid"], json_only["published"]["total_score"]) == (19, 70.0)
    assert json_only["published"]["audit_concerns"] == ["thin liquidity"]
    assert (with_ledger["published_netuid"], with_ledger["published"]) == (
        json_only["published_netuid"],
        json_only["published"],
    )


def test_audit_treats_a_ledger_long_failing_the_publish_gate_as_a_hold(tmp_path, monkeypatch):
    _paths, db = _arm_ledger(tmp_path, monkeypatch)
    day = _today()
    _patch_publishable_tick(monkeypatch, day)
    tick_mod.run_daily_ledger_tick([dict(_SN)], {}, feed_source="taomarketcap")
    conn = sqlite3.connect(db)
    try:
        with conn:
            conn.execute(
                "UPDATE decision_display_blobs SET payload_json = "
                "json_set(payload_json, '$.pick.final_confidence', 0.01)"
            )
    finally:
        conn.close()
    _stub_oracle(monkeypatch)

    payload = audit.run_audit_for_date([], {}, day, save=False)

    assert payload["action"] == "HOLD"


def test_audit_of_a_retracted_pick_is_no_pick(ledger, monkeypatch):
    ledger.sql(
        "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind) "
        "VALUES (?, 99, 'test', 'retraction')",
        (ledger.day,),
    )
    _stub_oracle(monkeypatch)

    payload = audit.run_audit_for_date([], {}, ledger.day, save=False)

    assert (payload["status"], payload["verdict"], payload["category"]) == ("no_pick", "SKIP", "no_row")
