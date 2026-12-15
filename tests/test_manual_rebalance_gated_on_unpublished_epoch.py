"""POST /api/learning/rebalance-weights must not persist weights while an epoch archive is unpublished."""

from __future__ import annotations

import hashlib
import json

import pytest
from fastapi.testclient import TestClient

import internal.learning.ledger_heal as ledger_heal
from internal.council import weights

from tests.test_boot_rebalance_gated_on_unpublished_epoch import (  # noqa: F401  (ledger is a fixture)
    EXPECTED_QUANT_FULL_LEDGER,
    REQ_2,
    ledger,
)

URL = "/api/learning/rebalance-weights"


@pytest.fixture
def client():
    import server

    return TestClient(server.app)


def test_manual_rebalance_refused_while_epoch_unpublished(ledger, tmp_path, client):
    resp = client.post(URL)
    assert resp.status_code == 409
    assert "epoch_archive_unpublished" in json.dumps(resp.json())
    assert not (tmp_path / "data" / "soul_map.json").exists()
    assert weights.load_weights()["quant"] == 1.0


def test_manual_rebalance_dry_run_still_answers_while_epoch_unpublished(ledger, tmp_path, client):
    resp = client.post(URL, params={"dry_run": "true"})
    assert resp.status_code == 200
    assert not (tmp_path / "data" / "soul_map.json").exists()


def test_manual_rebalance_saves_when_every_receipt_is_published(ledger, client):
    (ledger / f".staging-{REQ_2}.json").rename(ledger / "pre-epoch-2026-01-02T000000Z-bbbbbbbb.json")
    resp = client.post(URL)
    assert resp.status_code == 200
    assert round(weights.load_weights()["quant"], 3) == EXPECTED_QUANT_FULL_LEDGER


def _assert_ledger_lock_held():
    from internal.learning import predictions_store

    with pytest.raises(predictions_store.FileLockTimeout):
        with predictions_store.locked_predictions_file(timeout_seconds=0.2):
            pass


def test_gate_and_rebalance_share_one_predictions_lock(ledger):
    """A reset commits its receipt under this lock, so none can land between the gate read and the replay."""
    (ledger / f".staging-{REQ_2}.json").rename(ledger / "pre-epoch-2026-01-02T000000Z-bbbbbbbb.json")
    seen = []
    outcome = ledger_heal.run_rebalance_unless_blocked(lambda: seen.append(_assert_ledger_lock_held()) or "done")
    assert (outcome, seen) == (ledger_heal.RebalanceOutcome("ran", "done"), [None])


def test_manual_route_holds_the_lock_across_the_rebalance(ledger, client, monkeypatch):
    (ledger / f".staging-{REQ_2}.json").rename(ledger / "pre-epoch-2026-01-02T000000Z-bbbbbbbb.json")
    seen = []

    def probe(**kwargs):
        _assert_ledger_lock_held()
        seen.append(kwargs)
        return {}

    monkeypatch.setattr(weights, "rebalance_council_weights", probe)
    assert client.post(URL).status_code == 200
    assert seen == [{"replay_share": 0.7, "save": True}]


def test_blocked_gate_never_calls_rebalance(ledger):
    called = []
    assert ledger_heal.run_rebalance_unless_blocked(lambda: called.append(1)) == ledger_heal.RebalanceOutcome("unpublished")
    assert called == []


def test_lock_timeout_fails_closed(ledger, monkeypatch):
    from internal.learning import predictions_store

    # Publish epoch 2 first, so the gate passes and only the lock timeout can stop the rebalance.
    (ledger / f".staging-{REQ_2}.json").rename(ledger / "pre-epoch-2026-01-02T000000Z-bbbbbbbb.json")
    monkeypatch.setattr(
        predictions_store, "locked_predictions_file",
        lambda *a, **k: (_ for _ in ()).throw(predictions_store.FileLockTimeout("busy")),
    )
    called = []
    assert ledger_heal.run_rebalance_unless_blocked(lambda: called.append(1)) == ledger_heal.RebalanceOutcome("lock_busy")
    assert called == []


def test_route_returns_409_with_retry_after_while_real_lock_is_held(ledger, client, monkeypatch):
    import threading

    from internal.learning import predictions_store
    from internal.rate_limit import get_limiter

    get_limiter().reset()
    (ledger / f".staging-{REQ_2}.json").rename(ledger / "pre-epoch-2026-01-02T000000Z-bbbbbbbb.json")
    real_lock = predictions_store.locked_predictions_file
    monkeypatch.setattr(predictions_store, "locked_predictions_file", lambda: real_lock(timeout_seconds=0.3))
    held, release = threading.Event(), threading.Event()

    def hold():
        with real_lock():
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert held.wait(5)
        resp = client.post(URL)
    finally:
        release.set()
        holder.join(10)
    assert resp.status_code == 409
    assert resp.json()["detail"] == "predictions_lock_busy"
    assert resp.headers["Retry-After"] == "5"
    assert weights.load_weights()["quant"] == 1.0


@pytest.mark.parametrize("bad_name",["not-an-archive.json", "../outside.json"])
def test_archive_name_that_fails_the_writer_pattern_is_unpublished(tmp_path, bad_name):
    archive = tmp_path / "archive"
    archive.mkdir()
    raw = b'{"predictions": [], "resolved": []}'
    (tmp_path / "outside.json").write_bytes(raw)
    (archive / "not-an-archive.json").write_bytes(raw)
    ledger_path = tmp_path / "predictions.json"
    ledger_path.write_text(json.dumps({
        "predictions": [], "resolved": [],
        "epoch_history": [{
            "reset_request_id": "req-bad",
            "archive_name": bad_name,
            "archive_sha256": hashlib.sha256(raw).hexdigest(),
        }],
    }))
    assert ledger_heal.unpublished_epoch_receipts(
        predictions_path=str(ledger_path), archive_dir=str(archive)
    ) == ["req-bad"]
