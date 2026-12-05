"""#1603 Gemini round 2 (Q3): a malformed epoch_history fails closed instead of raising."""

from __future__ import annotations

import hashlib
import json
import sys

import pytest

from internal.learning import ledger_heal, predictions_store
from scripts import reset_accuracy_epoch

RESET_ID = "44444444-4444-4444-8444-444444444444"
ARCHIVE_NAME = "pre-epoch-2026-07-01T100000Z-44444444.json"
BAD_LISTS = [[None], [[]], ["x"], [1]]


def _ledger(path, epoch_history):
    path.write_text(
        json.dumps({"predictions": [{"id": "p-1", "netuid": 1, "name": "A", "direction": "up", "status": "pending"}],
                    "resolved": [], "stats": {}, "epoch_history": epoch_history}),
        encoding="utf-8",
    )


def _valid_receipt(dest):
    dest.mkdir(exist_ok=True)
    payload = b'{"predictions": []}'
    (dest / f".staging-{RESET_ID}.json").write_bytes(payload)
    return {"reset_request_id": RESET_ID, "archive_name": ARCHIVE_NAME,
            "archive_sha256": hashlib.sha256(payload).hexdigest()}


@pytest.mark.parametrize("bad", BAD_LISTS)
def test_reconcile_reports_non_dict_receipt_without_raising(tmp_path, bad):
    ledger, dest = tmp_path / "predictions.json", tmp_path / "archive"
    _ledger(ledger, bad)

    result = ledger_heal.reconcile_epoch_archives(predictions_path=str(ledger), archive_dir=str(dest))

    assert result == {
        "ok": False, "reason": "archive_publish_failed",
        "failures": [{"reset_request_id": None, "error": "invalid_epoch_receipt"}],
    }


@pytest.mark.parametrize("bad", BAD_LISTS)
def test_reconcile_still_publishes_valid_receipt_beside_bad_one(tmp_path, bad):
    ledger, dest = tmp_path / "predictions.json", tmp_path / "archive"
    _ledger(ledger, bad + [_valid_receipt(dest)])

    result = ledger_heal.reconcile_epoch_archives(predictions_path=str(ledger), archive_dir=str(dest))

    assert result["ok"] is False and result["reason"] == "archive_publish_failed"
    assert len(result["failures"]) == 1
    assert (dest / ARCHIVE_NAME).read_bytes() == b'{"predictions": []}'


def test_reconcile_rejects_non_list_epoch_history(tmp_path):
    ledger, dest = tmp_path / "predictions.json", tmp_path / "archive"
    _ledger(ledger, 123)

    result = ledger_heal.reconcile_epoch_archives(predictions_path=str(ledger), archive_dir=str(dest))

    assert result == {"ok": False, "reason": "epoch_history_invalid"}


@pytest.mark.parametrize("bad", BAD_LISTS + [123])
def test_archive_epoch_fails_closed_on_malformed_epoch_history(tmp_path, bad):
    ledger, dest = tmp_path / "predictions.json", tmp_path / "archive"
    _ledger(ledger, bad)
    before = ledger.read_bytes()

    result = ledger_heal.archive_predictions_epoch(
        reset_request_id=RESET_ID, predictions_path=str(ledger), archive_dir=str(dest), re_heal_daily=False
    )

    assert result == {"ok": False, "reason": "epoch_history_invalid", "heal": {"skipped": True}}
    assert ledger.read_bytes() == before
    assert json.loads(before)["predictions"][0]["id"] == "p-1"
    assert {p.name for p in dest.iterdir()} <= {".publish.lock"}


def test_reset_script_returns_structured_error_on_null_epoch_history(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    ledger = tmp_path / "predictions.json"
    _ledger(ledger, [None])
    monkeypatch.setattr(predictions_store, "PREDICTIONS_PATH", str(ledger))
    monkeypatch.setattr(ledger_heal, "ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setattr(sys, "argv", ["reset_accuracy_epoch.py", "--no-heal", "--request-id", RESET_ID])
    before = ledger.read_bytes()

    code = reset_accuracy_epoch.main()

    out = json.loads(capsys.readouterr().out)
    assert code == 1
    assert out["ok"] is False and out["reason"] == "epoch_history_invalid"
    assert ledger.read_bytes() == before
    assert (tmp_path / "data" / ".pending_reset_id").read_text() == RESET_ID
