"""#1603 Gemini fixes: epoch archive staging wedge and receipt path validation (items 4-5)."""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from internal.learning import ledger_heal, predictions_store

RESET_ID = "33333333-3333-4333-8333-333333333333"


def _row(pred_id, **extra):
    return {"id": pred_id, "netuid": 1, "name": "A", "direction": "up", "status": "resolved",
            "outcome": "hit", "correct": True, "created_at": "2026-07-01T10:00:00Z", **extra}


def _write(path, resolved):
    path.write_text(json.dumps({"predictions": [], "resolved": resolved, "stats": {}}), encoding="utf-8")


def test_same_request_retry_replaces_stale_uncommitted_stage(tmp_path):
    ledger = tmp_path / "predictions.json"
    archive_dir = str(tmp_path / "archive")
    _write(ledger, [{"outcome": "hit"}])

    first = ledger_heal.archive_predictions_epoch(
        reset_request_id=RESET_ID, predictions_path=str(ledger), archive_dir=archive_dir, re_heal_daily=False
    )
    assert first == {"ok": False, "reason": "persist_refused", "heal": {"skipped": True}}
    assert os.path.exists(os.path.join(archive_dir, f".staging-{RESET_ID}.json"))

    _write(ledger, [_row("r1")])
    new_bytes = ledger.read_bytes()
    retry = ledger_heal.archive_predictions_epoch(
        reset_request_id=RESET_ID, predictions_path=str(ledger), archive_dir=archive_dir, re_heal_daily=False
    )

    assert retry["ok"] is True, retry
    with open(retry["archive_path"], "rb") as handle:
        assert handle.read() == new_bytes
    assert not os.path.exists(os.path.join(archive_dir, f".staging-{RESET_ID}.json"))


def test_committed_request_with_mismatched_archive_still_refuses(tmp_path):
    ledger = tmp_path / "predictions.json"
    archive_dir = tmp_path / "archive"
    _write(ledger, [_row("r1")])
    done = ledger_heal.archive_predictions_epoch(
        reset_request_id=RESET_ID, predictions_path=str(ledger), archive_dir=str(archive_dir), re_heal_daily=False
    )
    assert done["ok"] is True
    with open(done["archive_path"], "ab") as handle:
        handle.write(b" tampered")

    again = ledger_heal.archive_predictions_epoch(
        reset_request_id=RESET_ID, predictions_path=str(ledger), archive_dir=str(archive_dir), re_heal_daily=False
    )

    assert again["ok"] is False
    assert again["reason"] == "archive_hash_mismatch"


def _staged_receipt(tmp_path, archive_name, request_id=RESET_ID):
    dest = tmp_path / "archive"
    dest.mkdir(exist_ok=True)
    payload = b'{"predictions": []}'
    (dest / f".staging-{RESET_ID}.json").write_bytes(payload)
    receipt = {
        "reset_request_id": request_id, "archive_name": archive_name,
        "archive_sha256": hashlib.sha256(payload).hexdigest(),
    }
    return dest, receipt


@pytest.mark.parametrize("escape", ["absolute", "dotdot"])
def test_publish_refuses_archive_name_outside_archive_dir(tmp_path, escape):
    outside = tmp_path / "escaped.json"
    name = str(outside) if escape == "absolute" else "../escaped.json"
    dest, receipt = _staged_receipt(tmp_path, name)

    with pytest.raises(ValueError):
        ledger_heal._publish_epoch_archive(str(dest), receipt)

    assert not outside.exists()
    assert (dest / f".staging-{RESET_ID}.json").exists()
    assert sorted(p.name for p in dest.iterdir() if not p.name.startswith(".publish")) == [
        f".staging-{RESET_ID}.json"
    ]


def test_publish_refuses_non_uuid_request_id(tmp_path):
    dest = tmp_path / "archive"
    (dest / ".staging-x").mkdir(parents=True)
    payload = b"{}"
    smuggled = tmp_path / "escape.json"
    smuggled.write_bytes(payload)
    receipt = {
        "reset_request_id": "x/../../escape", "archive_name": "pre-epoch-2026-07-01T100000Z-33333333.json",
        "archive_sha256": hashlib.sha256(payload).hexdigest(),
    }

    with pytest.raises(ValueError):
        ledger_heal._publish_epoch_archive(str(dest), receipt)

    assert smuggled.read_bytes() == payload
    assert not (dest / receipt["archive_name"]).exists()


def test_reconcile_reports_poisoned_receipt_without_writing_outside(tmp_path, monkeypatch):
    outside = tmp_path / "escaped.json"
    dest, receipt = _staged_receipt(tmp_path, str(outside))
    ledger = tmp_path / "predictions.json"
    ledger.write_text(
        json.dumps({"predictions": [], "resolved": [], "stats": {}, "epoch_history": [receipt]}),
        encoding="utf-8",
    )

    result = ledger_heal.reconcile_epoch_archives(predictions_path=str(ledger), archive_dir=str(dest))

    assert result["ok"] is False
    assert not outside.exists()
