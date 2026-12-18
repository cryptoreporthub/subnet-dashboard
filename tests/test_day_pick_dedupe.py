"""LEDGER-0 day pick dedupe: a pending older day row must not hide a published pick's row.

Pin: bcea3084 (#1731). Tests are failing-first: red on the pin, green after LEDGER-0.

Owned by LEDGER-0 (issue-ledger-0-draft). Allowed files: prediction_loop.py, predictions_store.py,
loop_health.py, ledger_heal.py, daily_pick_engine.py, resolver.py, state_vector.py, deduplication.py.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from internal.learning import prediction_loop
from internal.learning import predictions_store
from internal.learning.predictions_store import load_predictions
from internal.council.deduplication import dedupe_predictions

ROW = {
    "id": "day-pick-0e-fixture",
    "netuid": 135,
    "name": "SN135",
    "horizon_type": "day",
    "status": "pending",
    "action": "long",
    "predicted_pct": 6.0,
    "pick_date": "2026-12-13",
    "confidence": 0.61,
    "final_confidence": 0.61,
    "created_at": "2026-12-13T07:00:00Z",
}


def _older_pending_day_row(day: str = "2026-12-13") -> dict:
    row = dict(ROW)
    row["pick_date"] = day
    row["created_at"] = f"{day}T07:00:00Z"
    return row


def _seed_pending(predictions_path, rows, dst_bucket="predictions"):
    def _append(data, raw):
        data = dict(data)
        bucket = list(data.get(dst_bucket, []))
        bucket.extend(rows)
        data[dst_bucket] = bucket
        return data, [r.get("id") for r in rows], []
    predictions_store.mutate_predictions(
        _append, path=predictions_path, caller="test-0e", trigger="seed"
    )


def test_0e_day_pick_recorded_when_older_day_row_pending(tmp_path, monkeypatch):
    """A pending day row for netuid N from an older date does not stop the published
    day pick (same netuid, same day) from getting its row end-to-end through record_pick."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-13")
    _seed_pending(str(ledger), [older])

    pick = {
        "subnet": {"netuid": 135, "name": "SN135"},
        "confidence": 0.62,
        "expert_contributions": {"quant": 0.55},
        "action": "long",
    }
    subnet = {"netuid": 135, "name": "SN135", "price": 8.0}

    recorded = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger),
        pick_date="2026-12-16",
    )
    # The published pick must NOT be skipped just because an older day row is pending.
    assert recorded.kind is not prediction_loop.PickRecordKind.SKIPPED, recorded.reason
    assert recorded.prediction is not None
    assert recorded.prediction.get("horizon_type") == "day"
    assert recorded.prediction.get("netuid") == 135
    assert recorded.prediction.get("pick_date") == "2026-12-16"

    stored = load_predictions(path=str(ledger)).get("predictions") or []
    same_day_new_rows = [
        r for r in stored
        if r.get("netuid") == 135 and r.get("horizon_type") == "day"
        and r.get("id") == recorded.prediction["id"]
        and r.get("status") == "pending"
    ]
    assert same_day_new_rows, "the published pick row must be present and pending"


def test_0f_same_day_day_pick_still_deduped(tmp_path, monkeypatch):
    """A second day write for the same subnet on the SAME pick date is still skipped."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-16")
    _seed_pending(str(ledger), [older])

    pick = {
        "subnet": {"netuid": 135, "name": "SN135"},
        "confidence": 0.62,
        "expert_contributions": {"quant": 0.55},
        "action": "long",
    }
    subnet = {"netuid": 135, "name": "SN135", "price": 8.0}

    recorded = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger)
    )
    # The first write above should already exist (older pending row for the SAME pick
    # date). We record a second same-day pick: it must be a duplicate skip.
    recorded2 = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger)
    )
    assert recorded2.kind is prediction_loop.PickRecordKind.SKIPPED
    assert recorded2.reason == "duplicate"


def test_0f2_has_pending_duplicate_normalizes_iso_pick_date(tmp_path, monkeypatch):
    """P2 on #1748: has_pending_duplicate must treat a full ISO timestamp
    pick_date the same as the date-only day key (pick_date[:10]), so a caller
    forwarding created_at's timestamp still dedupes against the day row."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')
    _seed_pending(str(ledger), [_older_pending_day_row("2026-12-16")])

    assert predictions_store.has_pending_duplicate(
        135, "day", path=str(ledger), pick_date="2026-12-16T07:00:00Z"
    ) is True, "ISO-timestamp pick_date must dedupe against the 2026-12-16 row"
    assert predictions_store.has_pending_duplicate(
        135, "day", path=str(ledger), pick_date="2026-12-15T07:00:00Z"
    ) is False, "a different date must NOT dedupe"
    # B4a on #1748: empty/whitespace pick_date must not bypass the conservative
    # None sentinel (which takes the match-pending-day-row path).
    assert predictions_store.has_pending_duplicate(
        135, "day", path=str(ledger), pick_date=""
    ) is True, "empty pick_date must fall back to the None conservative path"
    assert predictions_store.has_pending_duplicate(
        135, "day", path=str(ledger), pick_date="   "
    ) is True, "whitespace pick_date must fall back to the None conservative path"


def test_0h_append_prediction_result_day_key_in_lock(tmp_path, monkeypatch):
    """append_prediction_result directly with an older pending day row commits the
    new row (proves the in-lock check, not only the pre-check)."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-13")
    _seed_pending(str(ledger), [older])

    new_row = {
        "id": "day-pick-0h-new",
        "netuid": 135,
        "name": "SN135",
        "horizon_type": "day",
        "status": "pending",
        "action": "long",
        "predicted_pct": 6.5,
        "pick_date": "2026-12-16",
        "confidence": 0.62,
        "final_confidence": 0.62,
        "created_at": "2026-12-16T08:00:00Z",
    }
    result = predictions_store.append_prediction_result(
        new_row, path=str(ledger)
    )
    assert result.outcome.name == "APPLIED", result.reason
    assert result.committed_keys, "the in-lock day-key check must NOT treat the older row as a duplicate"


def test_0i_two_pending_day_rows_resolve_independently():
    """Two pending day rows for the same netuid (different pick dates) are NOT
    collapsed by dedupe_predictions — a day row is keyed by pick date, not the
    5-minute near-duplicate bucket."""
    older = {
        "id": "day-a",
        "netuid": 135,
        "horizon_type": "day",
        "status": "pending",
        "predicted_pct": 6.0,
        "pick_date": "2026-12-13",
        "created_at": "2026-12-13T07:00:00Z",
    }
    newer = dict(older)
    newer.update({
        "id": "day-b",
        "pick_date": "2026-12-16",
        "created_at": "2026-12-16T08:00:00Z",
    })
    kept, duplicates = dedupe_predictions([older, newer])
    assert duplicates == []
    assert {r["id"] for r in kept} == {"day-a", "day-b"}
    # Independent resolution requires both to reach the resolver as pending rows.
    assert all(r.get("status") == "pending" for r in kept)


def test_0j_hour_duplicate_key_unchanged():
    """Two hour rows in the same 5-min bucket with same netuid+pct still dedupe."""
    now = "2026-12-16T08:00:00Z"
    hour_a = {
        "id": "hour-a", "netuid": 7, "horizon_type": "hour", "status": "pending",
        "predicted_pct": 2.0, "created_at": now,
    }
    hour_b = dict(hour_a)
    hour_b.update({"id": "hour-b", "created_at": "2026-12-16T08:03:00Z"})
    kept, duplicates = dedupe_predictions([hour_a, hour_b])
    assert len(kept) == 1
    assert len(duplicates) == 1
    assert duplicates[0]["outcome"] == "duplicate"


def test_0e2_production_call_without_pick_date_still_commits(tmp_path, monkeypatch):
    """Production call shape: record_pick(horizon_type='day') WITHOUT pick_date,
    with an older pending day row present, must COMMIT — the F1 machinery must
    not rely on the caller supplying pick_date (daily engine/heal omit it).

    Uses the daily_pick_engine statement-clone shape WITHOUT a root id, so the
    fresh-10-hex fallback at prediction_loop.py:357-358 is what is pinned:
    a statement clone with no nested netuid/id and no root id must not commit
    an id-less resolver-orphan row."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    older = _older_pending_day_row("2026-12-13")
    _seed_pending(str(ledger), [older])

    pick = {
        "subnet": {"netuid": 135, "name": "SN135"},
        "confidence": 0.62,
        "expert_contributions": {"quant": 0.55},
        "action": "long",
        # Production day-pick shape: nested prediction WITH statement but no
        # netuid/id, and NO root id — the clone uuid fallback must allocate.
        "prediction": {
            "statement": "SN135 predicted to move +0.5% within 24h",
            "horizon_hours": 24,
            "reference_price": 8.0,
            "predicted_pct": 0.5,
        },
    }
    subnet = {"netuid": 135, "name": "SN135", "price": 8.0}

    recorded = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger),
    )  # NOTE: no pick_date — production daily_pick_engine/ledger_heal shape.
    assert recorded.kind is not prediction_loop.PickRecordKind.SKIPPED, recorded.reason
    assert recorded.prediction is not None
    assert recorded.prediction.get("horizon_type") == "day"
    # P2 on #1748: a statement clone with neither a nested nor a root id must
    # get a fresh 10-hex id rather than commit an id-less resolver-orphan row.
    # (Deleting prediction_loop.py:357-358 must fail this test.)
    assert re.fullmatch(r"[0-9a-f]{10}", recorded.prediction.get("id") or ""), (
        recorded.prediction.get("id")
    )
    assert recorded.prediction.get("netuid") == 135, recorded.prediction.get("netuid")
    assert recorded.prediction.get("statement"), "statement must survive the clone"
    today = datetime.now(timezone.utc).date().isoformat()
    assert recorded.prediction.get("pick_date") == today, recorded.prediction.get("pick_date")

    stored = load_predictions(path=str(ledger)).get("predictions") or []
    same_day_new_rows = [
        r for r in stored
        if r.get("netuid") == 135 and r.get("horizon_type") == "day"
        and r.get("id") == recorded.prediction["id"] and r.get("status") == "pending"
    ]
    assert same_day_new_rows, "the published pick row must be present and pending"


def test_0e3_statement_bearing_pick_commits_with_netuid_stamped(tmp_path, monkeypatch):
    """Production pick shape (daily_pick_engine): the nested prediction.statement
    clone carries no netuid/id. record_pick must stamp identity so
    append_prediction_result commits a real ledger row, not APPLIED+empty."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    ledger = tmp_path / "data" / "predictions.json"
    ledger.write_text('{"predictions": [], "resolved": []}')

    pick = {
        "subnet": {"netuid": 7, "name": "SN7"},
        "confidence": 0.80,
        "action": "long",
        # Production shape: nested prediction dict WITH statement, NO netuid/id;
        # the root pick MAY carry an id (P2 on #1748) and record_pick must copy
        # it onto the clone so the committed row is the pick the caller meant.
        "id": "rootid1234",
        "prediction": {
            "statement": "SN7 predicted to move +1.0% within 24h",
            "horizon_hours": 24,
            "reference_price": 1.0,
            "predicted_pct": 1.0,
        },
    }
    subnet = {"netuid": 7, "name": "SN7", "price": 1.0}

    recorded = prediction_loop.record_pick(
        pick, subnet, horizon_type="day", predictions_path=str(ledger),
    )
    assert recorded.kind is not prediction_loop.PickRecordKind.SKIPPED, (
        f"expected commit, got {recorded.kind} reason={recorded.reason}"
    )
    assert recorded.prediction is not None
    assert recorded.prediction.get("netuid") == 7, recorded.prediction.get("netuid")
    assert recorded.prediction.get("statement"), "statement must survive"
    assert recorded.prediction.get("horizon_type") == "day"
    # The row must be a resolvable identity: an id-less row is skipped by the
    # resolver's reconcile (normalize_prediction_id id is None) — P1 on #1748.
    assert recorded.prediction.get("id"), "id must be allocated on the clone path"
    # The root pick's id must win over a fresh allocation (P2 on #1748) so the
    # stored row keeps its caller-visible identity.
    assert recorded.prediction.get("id") == "rootid1234"
    # A reconcile-able pending row also carries status and created_at (P2).
    assert recorded.prediction.get("status") == "pending", recorded.prediction.get("status")
    assert recorded.prediction.get("created_at"), "created_at must be stamped on the clone path"
    assert recorded.prediction.get("resolve_at"), "resolve_at must be derived on the clone path"
    assert recorded.prediction.get("name") == "SN7", recorded.prediction.get("name")

    stored = load_predictions(path=str(ledger)).get("predictions") or []
    row = [r for r in stored if r.get("netuid") == 7 and r.get("horizon_type") == "day"]
    assert row, "a pending day row for SN7 must exist"
    assert row[0].get("statement"), "the committed row must keep the statement"
    assert row[0].get("id") == recorded.prediction["id"], "committed id must match"


def test_0k_same_pick_date_day_rows_collapse_but_distinct_dates_survive():
    """P2 #3: dedupe_predictions collapses two day rows with the SAME
    (netuid, shadow, pick_date) key (true duplicates) but keeps distinct dates
    AND distinct shadow-ness both alive — a same-day HOLD shadow must not park
    the published LONG (F1 resolve-path, #1748)."""
    from internal.council.deduplication import dedupe_predictions

    def day_row(netuid, pick_date, pid, shadow=False):
        row = {
            "netuid": netuid, "horizon_type": "day", "id": pid,
            "pick_date": pick_date, "created_at": f"{pick_date}T07:00:00Z",
        }
        if shadow:
            row["shadow"] = True
        return row

    rows = [
        day_row(135, "2026-12-16", "a"),
        day_row(135, "2026-12-16", "b"),      # same netuid/shadow/date -> dup
        day_row(135, "2026-12-16", "s", shadow=True),  # same-day HOLD shadow — NOT a dup of live a
        day_row(135, "2026-12-15", "c"),      # distinct date -> survives
        day_row(9, "2026-12-16", "d"),        # distinct netuid -> survives
    ]
    kept, duplicates = dedupe_predictions(rows)
    kept_ids = {r["id"] for r in kept}
    dup_ids = {r["id"] for r in duplicates}
    assert kept_ids == {"a", "c", "d", "s"}, f"kept={kept_ids}"
    assert dup_ids == {"b"}, f"duplicates={dup_ids}"


def test_0k2_dedupe_day_key_matches_write_path_shadow():
    """Lint-pin from #1748 review: dedupe_predictions' day key must include the
    shadow bit, matching has_pending_duplicate's (netuid, shadow, pick_date), so
    a same-day HOLD shadow never parks the published LONG on the resolve path."""
    from internal.council.deduplication import dedupe_predictions
    from internal.learning.predictions_store import _day_pick_date

    def key(pred):
        return (pred["netuid"], bool(pred.get("shadow") or pred.get("counterfactual")), _day_pick_date(pred))

    # Same as test_0k: a live and a shadow on the same date are DIFFERENT keys.
    live = {"netuid": 135, "horizon_type": "day", "id": "l", "pick_date": "2026-12-16",
            "created_at": "2026-12-16T07:00:00Z", "status": "pending"}
    shadow = {"netuid": 135, "horizon_type": "day", "id": "s", "pick_date": "2026-12-16",
              "created_at": "2026-12-16T07:05:00Z", "status": "pending", "shadow": True}
    assert key(live) != key(shadow), "write-path keys must differ by shadow bit"
    kept, dups = dedupe_predictions([shadow, live])
    assert {r["id"] for r in kept} == {"l", "s"}, f"kept={ {r['id'] for r in kept} }"
    assert dups == [], f"dups={ [r['id'] for r in dups] }"
