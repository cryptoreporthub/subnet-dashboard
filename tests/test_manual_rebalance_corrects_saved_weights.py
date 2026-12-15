"""A weight saved before the epoch archive was published is corrected only by the operator, through the manual route."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from internal.council import weights

from tests.test_boot_rebalance_gated_on_unpublished_epoch import (  # noqa: F401  (ledger is a fixture)
    EXPECTED_QUANT_FULL_LEDGER,
    REQ_2,
    EPOCH_2_NAME,
    _row,
    ledger,
)

URL = "/api/learning/rebalance-weights"
SAVED_BEFORE_PUBLISH = 0.874


@pytest.fixture
def client():
    import server

    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _fresh_rate_limit():
    """The route is rate limited per process; earlier tests must not exhaust it for these POSTs."""
    from internal.rate_limit import get_limiter

    lim = get_limiter()
    if lim is not None:
        lim.reset()
    yield


@pytest.fixture
def wrong_saved_weight(ledger):
    """Only epoch 1 (6 misses) is published, so a rebalance now saves quant 0.874. Epoch 2 is then published."""
    weights.rebalance_council_weights(save=True)
    assert round(weights.load_weights()["quant"], 3) == SAVED_BEFORE_PUBLISH
    (ledger / f".staging-{REQ_2}.json").rename(ledger / EPOCH_2_NAME)
    return ledger


def _soul_map(tmp_path):
    return tmp_path / "data" / "soul_map.json"


def _quant():
    return round(weights.load_weights()["quant"], 3)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="gap: boot skips a saved weight that is not near flat, so 0.874 stays",
)
def test_boot_corrects_saved_0_874(wrong_saved_weight):
    weights.maybe_rebalance_council_weights_on_boot()
    assert _quant() == EXPECTED_QUANT_FULL_LEDGER


def test_window_closes_at_5_current_rows(wrong_saved_weight, tmp_path, client):
    path = tmp_path / "data" / "predictions.json"
    blob = json.loads(path.read_text())
    blob.setdefault("resolved", []).extend(_row(20 + i, True) for i in range(5))
    path.write_text(json.dumps(blob))

    resp = client.post(URL, params={"dry_run": "true"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["current_graded"] >= 5
    assert data["archive_used"] is False
    assert round(data["after"]["quant"], 3) != EXPECTED_QUANT_FULL_LEDGER


def test_dry_run_reports_and_writes_nothing(wrong_saved_weight, tmp_path, client):
    before_bytes = _soul_map(tmp_path).read_bytes()
    resp = client.post(URL, params={"dry_run": "true"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["archive_used"] is True
    assert round(data["before"]["quant"], 3) == SAVED_BEFORE_PUBLISH
    assert round(data["after"]["quant"], 3) == EXPECTED_QUANT_FULL_LEDGER
    assert _soul_map(tmp_path).read_bytes() == before_bytes


def _last_update(tmp_path):
    return json.loads(_soul_map(tmp_path).read_text())["adversarial_state"]["last_weight_update"]


def test_manual_save_corrects(wrong_saved_weight, tmp_path, client):
    resp = client.post(URL)
    assert resp.status_code == 200
    assert _quant() == EXPECTED_QUANT_FULL_LEDGER

    saved_bytes, saved_at = _soul_map(tmp_path).read_bytes(), _last_update(tmp_path)
    assert client.post(URL).status_code == 200
    assert _soul_map(tmp_path).read_bytes() == saved_bytes
    assert _last_update(tmp_path) == saved_at


def test_manual_save_refused_while_unpublished(ledger, tmp_path, client):
    weights.rebalance_council_weights(save=True)
    assert round(weights.load_weights()["quant"], 3) == SAVED_BEFORE_PUBLISH
    before_bytes = _soul_map(tmp_path).read_bytes()

    resp = client.post(URL)
    assert resp.status_code == 409
    assert "epoch_archive_unpublished" in json.dumps(resp.json())
    assert _quant() == SAVED_BEFORE_PUBLISH
    assert _soul_map(tmp_path).read_bytes() == before_bytes


def test_correct_weight_left_alone(wrong_saved_weight, tmp_path, client):
    assert client.post(URL).status_code == 200
    assert _quant() == EXPECTED_QUANT_FULL_LEDGER
    saved_bytes = _soul_map(tmp_path).read_bytes()

    assert client.post(URL).status_code == 200
    assert _soul_map(tmp_path).read_bytes() == saved_bytes
