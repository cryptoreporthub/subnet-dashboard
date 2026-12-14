"""API error sanitization — pure response builder and single-log convention."""

from __future__ import annotations

import logging
from unittest.mock import patch

from fastapi.testclient import TestClient

from internal.api_errors import public_error
from server import app


def test_public_error_builds_fixed_code_and_logs_nothing(caplog):
    with caplog.at_level(logging.DEBUG):
        default_payload = public_error()
        custom_payload = public_error("rebalance_failed")
    assert default_payload == {"status": "error", "error": "request_failed"}
    assert custom_payload == {"status": "error", "error": "rebalance_failed"}
    assert caplog.records == []


def test_public_error_caller_logs_once_with_traceback(caplog):
    secret = "CANARY_SECRET_/etc/shadow"
    client = TestClient(app)
    with caplog.at_level(logging.ERROR, logger="internal.learning.routes"):
        with patch(
            "internal.learning.pump_lead_train.train_offline",
            side_effect=RuntimeError(secret),
        ):
            resp = client.post("/api/learning/pump-lead/train")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"status": "error", "error": "pump_lead_train_failed"}
    assert secret not in resp.text
    assert secret not in str(resp.headers)
    matching = [
        r for r in caplog.records
        if r.name == "internal.learning.routes" and r.exc_info is not None
    ]
    assert len(matching) == 1
