"""Calibration retrain and learning POST guards (issue #1655)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import internal.calibration.routes as calibration_routes
import internal.learning.routes as learning_routes
from internal.calibration import pipeline
from internal.council import scenario_memory, weights
from internal.learning import expert_backfill, pump_lead_recover, pump_lead_train
from internal.rate_limit import get_limiter

_ADMIN = "issue-1655-admin"
_ADMIN_HEADERS = {"X-Calibration-Token": _ADMIN}
_RETRAIN = "/api/calibration/retrain"
_WORKER_ROUTES = [
    "/api/learning/trigger",
    "/api/predictions/resolver/run",
    "/api/learning/rebalance-weights",
    "/api/learning/backfill-expert-attribution",
    "/api/learning/pump-lead/recover",
    "/api/learning/pump-lead/train",
    "/api/scenario-memory",
    _RETRAIN,
]


def _web_off(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "web")
    monkeypatch.setenv("BACKGROUND_ON_WEB", "off")


def _worker(monkeypatch):
    monkeypatch.setenv("RUN_MODE", "worker")
    monkeypatch.delenv("BACKGROUND_ON_WEB", raising=False)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    import server

    monkeypatch.delenv("WRITE_API_TOKEN", raising=False)
    monkeypatch.delenv("CALIBRATION_ADMIN_TOKEN", raising=False)
    _worker(monkeypatch)
    # Stub every backing function so a request that slips past a guard cannot write data/.
    monkeypatch.setattr(weights, "rebalance_council_weights", lambda **_k: {"stub": True})
    monkeypatch.setattr(expert_backfill, "backfill_expert_attribution", lambda **_k: {"ok": True})
    monkeypatch.setattr(pump_lead_recover, "recover_overdue_pump_leads", lambda **_k: {"ok": True})
    monkeypatch.setattr(pump_lead_train, "train_offline", lambda **_k: {"stub": True})
    monkeypatch.setattr(scenario_memory, "add_scenario", lambda **_k: {"id": "stub"})
    class _Scheduler:
        def run_once(self):
            return {"ok": True}

    monkeypatch.setattr(learning_routes, "_ensure_resolver_scheduler", lambda: _Scheduler())
    monkeypatch.setattr(
        learning_routes, "get_prediction_resolver_scheduler_state", lambda: {"running": True}
    )
    had_limiter = hasattr(server.app.state, "limiter")
    prior_limiter = server.app.state.limiter if had_limiter else None
    lim = get_limiter()
    if lim is not None:
        server.app.state.limiter = lim
        lim.reset()
    yield
    if lim is not None:
        lim.reset()
    if had_limiter:
        server.app.state.limiter = prior_limiter
    elif hasattr(server.app.state, "limiter"):
        del server.app.state.limiter


@pytest.fixture
def client():
    import server

    return TestClient(server.app)


@pytest.fixture
def retrain_calls(monkeypatch):
    """Record pipeline entry points so a refused request is proven to do no work."""
    calls = []

    def _sync(**kw):
        calls.append(("sync", kw))
        return {"status": "dry_run", "would_fire": False}

    def _async(**kw):
        calls.append(("async", kw))
        return {"started": True}

    monkeypatch.setattr(calibration_routes, "run_calibration_pipeline", _sync)
    monkeypatch.setattr(calibration_routes, "start_retrain_async", _async)
    return calls


def _admin(monkeypatch):
    monkeypatch.setenv("CALIBRATION_ADMIN_TOKEN", _ADMIN)


@pytest.mark.parametrize(
    "headers",
    [{}, _ADMIN_HEADERS, {"Authorization": "Bearer "}],
    ids=["no-header", "any-token", "empty-bearer"],
)
def test_retrain_refuses_when_admin_token_unset(client, retrain_calls, headers):
    resp = client.post(_RETRAIN, json={"dry_run": True, "async": False}, headers=headers)
    assert resp.status_code == 403
    assert retrain_calls == []


def test_retrain_force_refused_when_admin_token_unset(client, retrain_calls):
    resp = client.post(_RETRAIN, json={"force": True, "async": False})
    assert resp.status_code == 403
    assert retrain_calls == []


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Calibration-Token": _ADMIN},
        {"X-Calibration-Token": f"  {_ADMIN}  "},
        {"Authorization": f"Bearer {_ADMIN}"},
        {"Authorization": f"bearer {_ADMIN}"},
    ],
    ids=["header", "padded-header", "bearer", "lowercase-bearer"],
)
def test_retrain_accepts_configured_admin_token(client, monkeypatch, retrain_calls, headers):
    _admin(monkeypatch)
    resp = client.post(_RETRAIN, json={"dry_run": True, "async": False}, headers=headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "dry_run"
    assert len(retrain_calls) == 1


def test_retrain_rejects_wrong_admin_token(client, monkeypatch, retrain_calls):
    _admin(monkeypatch)
    resp = client.post(_RETRAIN, json={}, headers={"X-Calibration-Token": "nope"})
    assert resp.status_code == 403
    assert retrain_calls == []


@pytest.mark.parametrize(
    "raw",
    [b'{"dry_run": true', b"[]", b'"x"', b"null", b"\xff\xfe"],
    ids=["truncated", "list", "string", "null", "not-utf8"],
)
def test_retrain_malformed_body_is_400_and_launches_nothing(client, monkeypatch, retrain_calls, raw):
    _admin(monkeypatch)
    resp = client.post(
        _RETRAIN,
        content=raw,
        headers={**_ADMIN_HEADERS, "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.json()["status"] == "error"
    assert retrain_calls == []


def test_retrain_malformed_body_without_token_is_403_and_launches_nothing(
    client, monkeypatch, retrain_calls
):
    _admin(monkeypatch)
    resp = client.post(
        _RETRAIN,
        content=b'{"dry_run": true',
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 403
    assert retrain_calls == []


@pytest.mark.parametrize("flag", ["dry_run", "force", "async"])
def test_retrain_string_flag_is_400_and_launches_nothing(client, monkeypatch, retrain_calls, flag):
    _admin(monkeypatch)
    resp = client.post(_RETRAIN, json={flag: "false"}, headers=_ADMIN_HEADERS)
    assert resp.status_code == 400
    assert retrain_calls == []


def test_retrain_empty_body_uses_defaults(client, monkeypatch, retrain_calls):
    _admin(monkeypatch)
    resp = client.post(_RETRAIN, headers=_ADMIN_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["status"] == "started"
    assert retrain_calls == [("async", {"dry_run": False, "force": False})]


def test_retrain_force_by_admin_bypasses_certification(client, monkeypatch, tmp_path):
    """Force is an admin power: authenticated admin gets it, regardless of the token being set."""
    _admin(monkeypatch)
    real = pipeline.run_calibration_pipeline

    def _isolated_pipeline(**kw):
        return real(
            soul_map_path=str(tmp_path / "soul_map.json"),
            predictions_path=str(tmp_path / "predictions.json"),
            **kw,
        )

    monkeypatch.setattr(calibration_routes, "run_calibration_pipeline", _isolated_pipeline)
    plain = client.post(_RETRAIN, json={"dry_run": True, "async": False}, headers=_ADMIN_HEADERS)
    forced = client.post(
        _RETRAIN, json={"dry_run": True, "async": False, "force": True}, headers=_ADMIN_HEADERS
    )
    assert plain.json()["would_fire"] is False
    assert forced.json()["would_fire"] is True


def test_wrong_admin_token_attempts_burn_the_strict_bucket(client, monkeypatch, retrain_calls):
    if get_limiter() is None:
        pytest.skip("rate limiting disabled")
    _admin(monkeypatch)
    statuses = [
        client.post(_RETRAIN, json={}, headers={"X-Calibration-Token": f"guess-{i}"}).status_code
        for i in range(31)
    ]
    assert statuses[:30] == [403] * 30
    assert statuses[30] == 429
    assert retrain_calls == []


@pytest.mark.parametrize("path", _WORKER_ROUTES)
def test_worker_only_routes_refuse_on_web_without_parsing_body(client, monkeypatch, retrain_calls, path):
    _admin(monkeypatch)
    _web_off(monkeypatch)
    resp = client.post(
        path,
        content=b"{garbage",
        headers={**_ADMIN_HEADERS, "Content-Type": "application/json"},
    )
    assert resp.status_code == 503
    assert "worker" in resp.json()["detail"].lower()
    assert retrain_calls == []


@pytest.mark.parametrize("path", _WORKER_ROUTES)
def test_refusals_on_web_do_not_burn_the_strict_bucket(client, monkeypatch, retrain_calls, path):
    if get_limiter() is None:
        pytest.skip("rate limiting disabled")
    _admin(monkeypatch)
    _web_off(monkeypatch)
    statuses = {
        client.post(path, json={}, headers=_ADMIN_HEADERS).status_code for _ in range(35)
    }
    assert statuses == {503}
    _worker(monkeypatch)
    assert client.post(path, json={}, headers=_ADMIN_HEADERS).status_code != 429
