"""Helium PR 1 proving tests — mapper, URI, atomic blob. No HTTP cutover."""
from __future__ import annotations

import json
import sqlite3
from urllib.request import pathname2url

import pytest

import internal.owner_guard as og
from internal.council_ledger.store import CouncilLedgerReader, CouncilLedgerWriter


_OPEN_HANDLES: list = []


def _writer(db_path: str) -> CouncilLedgerWriter:
    w = CouncilLedgerWriter(db_path)
    _OPEN_HANDLES.append(w)
    return w


def _connect(*args, **kwargs) -> sqlite3.Connection:
    conn = sqlite3.connect(*args, **kwargs)
    _OPEN_HANDLES.append(conn)
    return conn


@pytest.fixture(autouse=True)
def _close_open_handles():
    yield
    while _OPEN_HANDLES:
        _OPEN_HANDLES.pop().close()


@pytest.fixture
def ledger_db(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    yield str(tmp_path / "council.db")
    og.reset_owner_guard_for_tests()


def _rows(netuid: int = 19):
    return [{"netuid": netuid, "total_score": 9.0, "is_tradable": True}]


def test_reader_uri_hash_in_path_opens_real_db(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_GUARD_SKIP", "1")
    og.reset_owner_guard_for_tests()
    ok, _ = og.try_acquire_write_owner_lock()
    assert ok
    hashed = tmp_path / "unit#hash" / "council.db"
    hashed.parent.mkdir(parents=True)
    w = _writer(str(hashed))
    assert w.commit_daily_build(attempt_id="uri1", pick_date_utc="2026-12-19", as_of="2026-12-19T00:15:00Z", netuid=19, prediction_id="pred-uri1", scored_rows=_rows(19), kind='published_long').ok
    w.close()
    served = CouncilLedgerReader(str(hashed)).get_served_daily_pick("2026-12-19")
    assert served is not None
    assert served["action"] == "LONG"
    assert served["netuid"] == 19
    uri = f"file:{pathname2url(str(hashed.resolve()))}?mode=ro"
    conn = _connect(uri, uri=True)
    assert conn.execute("SELECT netuid FROM daily_decisions").fetchone()[0] == 19
    conn.close()
    og.reset_owner_guard_for_tests()


def test_blob_insert_failure_rolls_back_decision(ledger_db, monkeypatch):
    w = _writer(ledger_db)

    def boom(*_a, **_k):
        raise sqlite3.OperationalError("simulated_after_decision")

    monkeypatch.setattr(w, "_insert_display_blob", boom, raising=False)
    with pytest.raises(sqlite3.OperationalError):
        w.record_scheduler_hold(pick_date_utc="2026-12-19", reason="tick timeout")
    conn = _connect(ledger_db)
    assert conn.execute("SELECT COUNT(*) FROM daily_decisions").fetchone()[0] == 0
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "decision_display_blobs" in names:
        assert conn.execute("SELECT COUNT(*) FROM decision_display_blobs").fetchone()[0] == 0
    conn.close()


def test_five_kinds_serve_contract(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-19"
    assert w.commit_daily_build(attempt_id="h1", pick_date_utc=day, as_of=f"{day}T00:01:00Z", kind='data_hold', netuid=None, prediction_id=None, scored_rows=[]).ok
    hold = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert hold["action"] == "HOLD"
    assert hold["hold_kind"] == "data"
    assert hold["scheduler_hold"] is False
    assert hold["netuid"] is None

    assert w.commit_daily_build(attempt_id="p1", pick_date_utc=day, as_of=f"{day}T00:15:00Z", netuid=19, prediction_id="pred-19", scored_rows=_rows(19), kind='published_long').ok
    long = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert long["action"] == "LONG"
    assert long["netuid"] == 19
    assert long["hold_kind"] is None
    assert long["pick"] is None
    assert long["is_servable"] is False

    w.close()
    w = _writer(ledger_db)
    day2 = "2026-12-20"
    w.record_scheduler_hold(pick_date_utc=day2, reason="timeout")
    sched = CouncilLedgerReader(ledger_db).get_served_daily_pick(day2)
    assert sched["action"] == "HOLD"
    assert sched["hold_kind"] == "scheduler"
    assert sched["scheduler_hold"] is True
    assert sched["reason"] == "timeout"

    w.close()
    w = _writer(ledger_db)
    day3 = "2026-12-21"
    assert w.commit_daily_build(attempt_id="m1", pick_date_utc=day3, as_of=f"{day3}T00:15:00Z", kind='model_hold', netuid=None, prediction_id=None, scored_rows=[]).ok
    model = CouncilLedgerReader(ledger_db).get_served_daily_pick(day3)
    assert model["action"] == "HOLD"
    assert model["hold_kind"] == "model"
    assert model["netuid"] is None


def test_retraction_is_not_served(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-22"
    assert w.commit_daily_build(attempt_id="r0", pick_date_utc=day, as_of=f"{day}T00:15:00Z", netuid=19, prediction_id="pred-r0", scored_rows=_rows(19), kind='published_long').ok
    result = w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="r1",
        successor_prediction_id=None,
        as_of=f"{day}T01:00:00Z",
        successor_scored_rows=[],
    )
    assert result.ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served["action"] == "HOLD"
    assert served["hold_kind"] == "model"
    assert served["netuid"] is None
    assert served.get("decision") != "retraction"
    kinds = [
        r[0]
        for r in _connect(ledger_db).execute(
            "SELECT kind FROM daily_decisions WHERE pick_date_utc=? ORDER BY seq",
            (day,),
        )
    ]
    assert "retraction" in kinds


def test_latest_retraction_without_successor_serves_none(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-25"
    assert w.commit_daily_build(attempt_id="hs1", pick_date_utc=day, as_of=f"{day}T00:01:00Z", kind='data_hold', netuid=None, prediction_id=None, scored_rows=[]).ok
    conn = _connect(ledger_db)
    conn.execute(
        """
        INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind, build_id, netuid)
        VALUES (?, 3, ?, 'retraction', NULL, NULL)
        """,
        (day, "dec-ret-hs"),
    )
    conn.commit()
    conn.close()
    w.close()
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served is None


def test_published_long_missing_blob_is_degraded_shell(ledger_db, monkeypatch):
    w = _writer(ledger_db)
    monkeypatch.setattr(w, "_insert_display_blob", lambda *a, **k: None, raising=False)
    assert w.commit_daily_build(attempt_id="empty", pick_date_utc="2026-12-23", as_of="2026-12-23T00:15:00Z", netuid=19, prediction_id="pred-empty", scored_rows=_rows(19), kind='published_long').ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick("2026-12-23")
    assert served is not None
    assert served.get("is_servable") is False
    assert served.get("pick") in (None, {})


def test_commit_non_long_rejects_netuid(ledger_db):
    w = _writer(ledger_db)
    res = w.commit_daily_build(
        attempt_id="nuid",
        pick_date_utc="2026-12-24",
        as_of="2026-12-24T00:15:00Z",
        kind="model_hold",
        netuid=19,
        prediction_id=None,
        scored_rows=[],
    )
    assert res.ok is False
    assert "netuid" in (res.error or "")
    count = _connect(ledger_db).execute(
        "SELECT COUNT(*) FROM daily_decisions WHERE pick_date_utc=?",
        ("2026-12-24",),
    ).fetchone()[0]
    assert count == 0
    w.close()


def _served_row(pick_date: str, action: str, netuid: int = 19, hold_kind: str = None):
    """A display row shaped like tick._daily_pick_row for the public commit helpers."""
    return {
        "status": "ok",
        "date": pick_date,
        "timestamp_utc": f"{pick_date}T00:15:00Z",
        "action": action,
        "reason": None,
        "pick": {"netuid": netuid, "action": "LONG"} if action == "LONG" else None,
        "candidate": None,
        "hold_kind": hold_kind,
        "feed_source": "live",
        "market_context": {"sentiment": "neutral"},
        "build_started_at": f"{pick_date}T00:01:00Z",
        "regime": "calm",
        "rotation_summary": {},
    }


def test_published_long_writes_display_row_and_mirror_event(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-25"
    res = w.commit_daily_build(attempt_id="dl1", pick_date_utc=day, as_of=f"{day}T00:15:00Z", netuid=19, prediction_id="pred-dl1", scored_rows=_rows(19), outbox_decision_row=_served_row(day, "LONG"), kind='published_long')
    assert res.ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served is not None
    assert served.get("is_servable") is True
    assert served.get("pick", {}).get("netuid") == 19
    conn = _connect(ledger_db)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM outbox_events WHERE pick_date_utc=?", (day,))]
    conn.close()
    assert "mirror_decision" in kinds
    w.close()


def test_model_hold_writes_display_row_and_mirror_event(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-26"
    res = w.commit_daily_build(attempt_id="mh-dl1", pick_date_utc=day, as_of=f"{day}T00:15:00Z", outbox_decision_row=_served_row(day, "HOLD", hold_kind="model"), kind='model_hold', netuid=None, prediction_id=None, scored_rows=[])
    assert res.ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served.get("is_servable") is True
    assert served.get("hold_kind") == "model"
    conn = _connect(ledger_db)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM outbox_events WHERE pick_date_utc=?", (day,))]
    conn.close()
    assert "mirror_decision" in kinds
    w.close()


def test_data_hold_writes_display_row_and_mirror_event(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-27"
    res = w.commit_daily_build(attempt_id="dh-dl1", pick_date_utc=day, as_of=f"{day}T00:15:00Z", outbox_decision_row=_served_row(day, "HOLD", hold_kind="data"), kind='data_hold', netuid=None, prediction_id=None, scored_rows=[])
    assert res.ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served.get("is_servable") is True
    assert served.get("hold_kind") == "data"
    conn = _connect(ledger_db)
    kinds = [r[0] for r in conn.execute("SELECT kind FROM outbox_events WHERE pick_date_utc=?", (day,))]
    conn.close()
    assert "mirror_decision" in kinds
    w.close()


def test_v2_backfill_keeps_newest_duplicate_nulls_overflow_and_skips_bool(tmp_path):
    from internal.council_ledger.store import migrate

    db = str(tmp_path / "council.db")
    migrate(db)
    conn = _connect(db)
    conn.execute("DELETE FROM schema_migrations WHERE version = 2")
    conn.execute("DELETE FROM decision_display_blobs")
    for i, date in enumerate(["2026-12-10", "2026-12-12", "2026-12-13"]):
        conn.execute(
            "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind, netuid)"
            " VALUES (?, 1, ?, 'published_long', 19)",
            (date, f"d{i}"),
        )
    dup = '{"pick_date_utc":"2026-12-10","decision_seq":1,"daily_pick_row":{"status":%s}}'
    conn.execute(
        "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at)"
        " VALUES ('a1', '2026-12-10', 'mirror_decision', ?, 't')",
        (dup % '"stale_first"',),
    )
    conn.execute(
        "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at)"
        " VALUES ('a2', '2026-12-10', 'mirror_decision', ?, 't')",
        (dup % '"newest"',),
    )
    conn.execute(
        "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at)"
        " VALUES ('b1', '2026-12-12', 'mirror_decision', ?, 't')",
        ('{"pick_date_utc":"2026-12-12","decision_seq":true,"daily_pick_row":{"status":"from_bool"}}',),
    )
    conn.execute(
        "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at)"
        " VALUES ('c1', '2026-12-13', 'mirror_decision', ?, 't')",
        ('{"pick_date_utc":"2026-12-13","decision_seq":1,"daily_pick_row":{"status":"inf","regime":1e400}}',),
    )
    conn.commit()
    conn.close()

    migrate(db)

    conn = _connect(db)
    rows = conn.execute(
        "SELECT pick_date_utc, seq, payload_json FROM decision_display_blobs ORDER BY pick_date_utc"
    ).fetchall()
    conn.close()
    assert rows == [
        ("2026-12-10", 1, '{"status": "newest"}'),
        ("2026-12-13", 1, '{"regime": null, "status": "inf"}'),
    ]


def test_served_long_requires_feed_source_and_column_netuid_wins(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-28"
    row = _served_row(day, "LONG")
    row["feed_source"] = None
    row["pick"] = {"netuid": 99, "action": "LONG"}
    assert w.commit_daily_build(
        attempt_id="ns1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=19,
        prediction_id="pred-ns1",
        scored_rows=_rows(19),
        outbox_decision_row=row,
    ).ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served["is_servable"] is False
    assert served["netuid"] == 19
    assert served["pick"] is None
    w.close()


def test_served_long_column_netuid_overrides_blob_pick(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-31"
    row = _served_row(day, "LONG")
    row["pick"] = {"netuid": 99, "action": "LONG"}
    assert w.commit_daily_build(
        attempt_id="ns2",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=19,
        prediction_id="pred-ns2",
        scored_rows=_rows(19),
        outbox_decision_row=row,
    ).ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served["is_servable"] is True
    assert served["pick"]["netuid"] == 19
    w.close()


def test_hold_never_carries_a_pick(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-29"
    row = _served_row(day, "HOLD", hold_kind="data")
    row["pick"] = {"netuid": 19}
    assert w.commit_daily_build(
        attempt_id="hp1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="data_hold",
        netuid=None,
        prediction_id=None,
        scored_rows=[],
        outbox_decision_row=row,
    ).ok
    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    assert served["action"] == "HOLD"
    assert served["pick"] is None
    w.close()


def test_unknown_display_keys_are_not_persisted(ledger_db):
    w = _writer(ledger_db)
    day = "2026-12-30"
    row = _served_row(day, "LONG")
    row["custom_extra"] = "dropped"
    assert w.commit_daily_build(
        attempt_id="uk1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=19,
        prediction_id="pred-uk1",
        scored_rows=_rows(19),
        outbox_decision_row=row,
    ).ok
    conn = _connect(ledger_db)
    raw = conn.execute(
        "SELECT payload_json FROM decision_display_blobs WHERE pick_date_utc=?", (day,)
    ).fetchone()[0]
    conn.close()
    assert "custom_extra" not in raw
    w.close()


def test_retract_successor_blob_matches_outbox_row_when_row_omitted(ledger_db):
    w = _writer(ledger_db)
    day = "2027-01-02"
    assert w.commit_daily_build(
        attempt_id="rt1",
        pick_date_utc=day,
        as_of=f"{day}T00:15:00Z",
        kind="published_long",
        netuid=19,
        prediction_id="pred-rt1",
        scored_rows=_rows(19),
        outbox_decision_row=_served_row(day, "LONG"),
    ).ok
    res = w.retract_gate_recheck(
        pick_date_utc=day,
        successor_kind="model_hold",
        successor_netuid=None,
        successor_attempt_id="rt2",
        successor_prediction_id=None,
        as_of=f"{day}T01:00:00Z",
        successor_scored_rows=[],
    )
    assert res.ok
    conn = _connect(ledger_db)
    seq = res.decision.seq
    import json as _json
    blob = _json.loads(
        conn.execute(
            "SELECT payload_json FROM decision_display_blobs WHERE pick_date_utc=? AND seq=?",
            (day, seq),
        ).fetchone()[0]
    )
    outbox = _json.loads(
        conn.execute(
            "SELECT payload_json FROM outbox_events WHERE pick_date_utc=? AND kind='mirror_decision'"
            " ORDER BY rowid DESC LIMIT 1",
            (day,),
        ).fetchone()[0]
    )
    conn.close()
    assert outbox["daily_pick_row"]["netuid"] is None
    assert blob == {}
    w.close()




def _blob_rows(db: str):
    conn = _connect(db)
    try:
        return conn.execute(
            "SELECT pick_date_utc, seq, payload_json FROM decision_display_blobs ORDER BY pick_date_utc, seq"
        ).fetchall()
    finally:
        conn.close()


@pytest.mark.parametrize("first_call_only", [True, False], ids=["first_call_only", "every_call"])
def test_migrate_v2_race_leaves_existing_blobs_unchanged(ledger_db, monkeypatch, first_call_only):
    from internal.council_ledger import store

    day = "2026-12-29"
    w = _writer(ledger_db)
    assert w.commit_daily_build(attempt_id="race1", pick_date_utc=day, as_of=f"{day}T00:15:00Z", netuid=19, prediction_id="pred-race1", scored_rows=_rows(19), outbox_decision_row=_served_row(day, "LONG"), kind='published_long').ok
    w.close()
    before = _blob_rows(ledger_db)
    assert len(before) == 1

    real = store._schema_max_version
    calls = []

    def fake(conn):
        calls.append(1)
        if not first_call_only or len(calls) == 1:
            return 1
        return real(conn)

    monkeypatch.setattr(store, "_schema_max_version", fake)
    store.migrate(ledger_db)

    assert len(calls) == 2
    assert _blob_rows(ledger_db) == before


def test_v2_backfill_warns_once_with_skipped_count(tmp_path, caplog):
    import logging

    from internal.council_ledger.store import migrate

    db = str(tmp_path / "council.db")
    migrate(db)
    conn = _connect(db)
    conn.execute("DELETE FROM schema_migrations WHERE version = 2")
    conn.execute("DELETE FROM decision_display_blobs")
    for i, date in enumerate(["2026-12-10", "2026-12-11", "2026-12-12"]):
        conn.execute(
            "INSERT INTO daily_decisions(pick_date_utc, seq, decision_id, kind, netuid)"
            " VALUES (?, 1, ?, 'published_long', 19)",
            (date, f"d{i}"),
        )
    conn.execute(
        "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at)"
        " VALUES ('bad', '2026-12-10', 'mirror_decision', ?, 't')",
        ('{"pick_date_utc":"2026-12-10","decision_seq":1,"daily_pick_row":"not_a_dict"}',),
    )
    conn.execute(
        "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at)"
        " VALUES ('ok', '2026-12-11', 'mirror_decision', ?, 't')",
        ('{"pick_date_utc":"2026-12-11","decision_seq":1,"daily_pick_row":{"status":"good"}}',),
    )
    conn.execute(
        "INSERT INTO outbox_events(event_id, pick_date_utc, kind, payload_json, created_at)"
        " VALUES ('malformed', '2026-12-12', 'mirror_decision', ?, 't')",
        ("{not json",),
    )
    conn.commit()
    conn.close()

    with caplog.at_level(logging.WARNING, logger="internal.council_ledger.store"):
        migrate(db)

    assert _blob_rows(db) == [("2026-12-11", 1, '{"status": "good"}')]
    warnings = [r for r in caplog.records if "backfill skipped" in r.getMessage()]
    assert len(warnings) == 1
    assert " 1 " in warnings[0].getMessage()


def test_v1_state_db_without_blob_table_serves_column_identity(ledger_db):
    day = "2026-12-30"
    w = _writer(ledger_db)
    assert w.commit_daily_build(attempt_id="v1", pick_date_utc=day, as_of=f"{day}T00:15:00Z", netuid=19, prediction_id="pred-v1", scored_rows=_rows(19), outbox_decision_row=_served_row(day, "LONG"), kind='published_long').ok
    w.close()
    expected = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
    conn = _connect(ledger_db)
    conn.execute("DROP TABLE decision_display_blobs")
    conn.execute("DELETE FROM schema_migrations WHERE version = 2")
    conn.commit()
    conn.close()

    served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)

    assert served is not None
    assert served["action"] == "LONG"
    assert served["netuid"] == 19
    assert served["is_servable"] is False
    assert served["pick"] is None
    assert expected["is_servable"] is True


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_market_context_does_not_roll_back_daily_pick(ledger_db, bad):
    w = _writer(ledger_db)
    day = "2027-01-03"
    row = _served_row(day, "LONG")
    row["market_context"] = {"sentiment": "neutral", "subnet_change_pct": bad, "nested": [bad, 1.5]}
    try:
        res = w.commit_daily_build(
            attempt_id="nan1",
            pick_date_utc=day,
            as_of=f"{day}T00:15:00Z",
            kind="published_long",
            netuid=19,
            prediction_id="pred-nan1",
            scored_rows=_rows(19),
            outbox_decision_row=row,
        )
        assert res.ok
        served = CouncilLedgerReader(ledger_db).get_served_daily_pick(day)
        assert served["is_servable"] is True
        assert served["pick"]["netuid"] == 19
        assert served["market_context"] == {"sentiment": "neutral", "subnet_change_pct": None, "nested": [None, 1.5]}
        conn = _connect(ledger_db)
        try:
            assert conn.execute("SELECT COUNT(*) FROM daily_decisions").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0] > 0
            outbox = conn.execute(
                "SELECT json_valid(payload_json), payload_json FROM outbox_events"
                " WHERE kind='mirror_decision'"
            ).fetchall()
            assert outbox
            for valid, payload in outbox:
                assert valid == 1
                row_json = json.loads(payload)["daily_pick_row"]
                assert row_json["market_context"] == {
                    "sentiment": "neutral",
                    "subnet_change_pct": None,
                    "nested": [None, 1.5],
                }
            blob = conn.execute(
                "SELECT payload_json FROM decision_display_blobs WHERE pick_date_utc=?", (day,)
            ).fetchone()[0]
            assert json.loads(blob)["market_context"]["subnet_change_pct"] is None
        finally:
            conn.close()
    finally:
        w.close()


def test_non_finite_decision_audit_is_stored_as_valid_json(ledger_db):
    w = _writer(ledger_db)
    day = "2027-01-04"
    try:
        res = w.commit_daily_build(
            attempt_id="nan2",
            pick_date_utc=day,
            as_of=f"{day}T00:15:00Z",
            kind="published_long",
            netuid=19,
            prediction_id="pred-nan2",
            scored_rows=_rows(19),
            outbox_decision_row=_served_row(day, "LONG"),
            decision_audit={"confidence_components": {"x": float("nan"), "y": 1.5}},
        )
        assert res.ok
        conn = _connect(ledger_db)
        try:
            valid, text = conn.execute(
                "SELECT json_valid(confidence_components_json), confidence_components_json"
                " FROM daily_decisions WHERE pick_date_utc=?",
                (day,),
            ).fetchone()
            assert valid == 1
            assert json.loads(text) == {"x": None, "y": 1.5}
        finally:
            conn.close()
    finally:
        w.close()
