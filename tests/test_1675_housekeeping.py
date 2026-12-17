"""Red regression tests for issue #1675 (must FAIL on main@a8a53282)."""
import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.requests import Request

from internal.investigation import service as inv
from server import add_cors_headers, app
from tests.fail_closed_testutil import stub_ok_council_publish_feed

TODAY = datetime.now(timezone.utc).date().isoformat()
MARK = "ENVMARK"


def _picks_file(tmp_path, monkeypatch, chdir=True):
    """Env-pointed picks file with a marked published pick; cwd isolated."""
    if chdir:
        monkeypatch.chdir(tmp_path)
    path = tmp_path / "elsewhere" / "picks.json"
    path.parent.mkdir()
    row = {
        "date": TODAY,
        "action": "LONG",
        "feed_source": "taomarketcap",
        "pick": {
            "subnet": {"netuid": 7777, "name": MARK},
            "final_confidence": 0.8,
            "audit": {"approved": True},
            "prediction": {"reference_price": 1.0},
            "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 2.0},
        },
    }
    path.write_text(json.dumps([row]))
    monkeypatch.setenv("DAILY_PICKS_PATH", str(path))
    return path


# ---- Claim 1: DAILY_PICKS_PATH honoured at call time everywhere -------------

def test_1675_daily_pick_engine_reads_env_path(tmp_path, monkeypatch):
    from internal.council import daily_pick_engine as e
    _picks_file(tmp_path, monkeypatch)
    assert [r.get("date") for r in e._load()] == [TODAY]


def test_1675_daily_pick_engine_writes_env_path(tmp_path, monkeypatch):
    from internal.council import daily_pick_engine as e
    path = _picks_file(tmp_path, monkeypatch)
    path.write_text(json.dumps([{"date": "2020-01-01", "action": "HOLD"}]))
    assert e._save([{"date": TODAY, "action": "LONG", "pick": {}}])
    rows = {r["date"]: r for r in json.loads(path.read_text())}
    assert set(rows) == {"2020-01-01", TODAY}
    assert rows[TODAY]["action"] == "LONG"
    assert not (tmp_path / "data" / "daily_picks.json").exists()


def test_1675_pick_selection_audit_reads_env_path(tmp_path, monkeypatch):
    from internal.council import pick_selection_audit as a
    _picks_file(tmp_path, monkeypatch)
    assert [r.get("date") for r in a.load_daily_picks()] == [TODAY]


def test_1675_letter_generator_reads_env_path(tmp_path, monkeypatch):
    from internal.letter import generator as g
    _picks_file(tmp_path, monkeypatch)
    assert [r.get("date") for r in g._load_daily_picks()] == [TODAY]


def test_1675_ledger_heal_reads_env_path(tmp_path, monkeypatch):
    from internal.learning import ledger_heal as h
    _picks_file(tmp_path, monkeypatch)
    rec = h._today_record()
    assert rec is not None and rec.get("date") == TODAY


def test_1675_brain_letter_reads_env_path(tmp_path, monkeypatch):
    from internal.letter import brain_letter as b
    _picks_file(tmp_path, monkeypatch, chdir=False)
    assert b._today_pick_block().get("name") == MARK


def test_1675_chat_context_reads_env_path(tmp_path, monkeypatch):
    from internal.simivision import chat_service as c

    _picks_file(tmp_path, monkeypatch, chdir=False)
    stub_ok_council_publish_feed(monkeypatch)
    monkeypatch.setitem(c._CHAT_CONTEXT_CACHE, "ctx", None)
    monkeypatch.setitem(c._CHAT_CONTEXT_CACHE, "at", 0)
    ctx = c.build_chat_context()
    assert (ctx.get("daily_pick") or {}).get("pick", {}).get("subnet", {}).get("name") == MARK


# ---- Claim 2: investigation cache / service ---------------------------------

@pytest.fixture
def cache_db(tmp_path, monkeypatch):
    db = str(tmp_path / "inv.db")
    monkeypatch.setattr(inv, "CACHE_DB", db)
    return db


def _count_connects(db, fn):
    real = sqlite3.connect
    n = {"c": 0}

    def _connect(path, *a, **k):
        if str(path) == db:
            n["c"] += 1
        return real(path, *a, **k)

    with patch("sqlite3.connect", side_effect=_connect):
        fn()
    return n["c"]


def test_1675_cache_set_uses_one_connection_after_first(cache_db):
    inv._cache_set("k1", {"status": "success"})
    assert _count_connects(cache_db, lambda: inv._cache_set("k2", {"status": "success"})) == 0


def test_1675_cache_db_uses_wal(cache_db):
    inv._cache_set("k1", {"status": "success"})
    conn = sqlite3.connect(cache_db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        conn.close()


def test_1675_cache_set_prunes_expired_rows(cache_db, monkeypatch):
    monkeypatch.setattr(inv, "CACHE_TTL_SECONDS", 180)
    inv._cache_set("old", {"status": "success"})
    conn = sqlite3.connect(cache_db)
    conn.execute("UPDATE investigation_cache SET cached_at = cached_at - 100000")
    conn.commit()
    conn.close()
    inv._cache_set("new", {"status": "success"})
    conn = sqlite3.connect(cache_db)
    try:
        keys = {r[0] for r in conn.execute("SELECT cache_key FROM investigation_cache")}
    finally:
        conn.close()
    assert keys == {"new"}


def test_1675_trace_wallet_flow_reuses_wallet_cache(cache_db, monkeypatch):
    calls = []

    def _fake(wallet, *, limit=50):
        calls.append(wallet)
        return {"status": "success", "wallet": wallet, "transfers_out": [], "delegation_events": []}

    monkeypatch.setattr(inv, "_investigate_wallet", _fake)
    inv.trace_wallet_flow("W1", counterparty="W2")
    inv.trace_wallet_flow("W1", counterparty="W3")  # different flow key, same wallets
    assert calls.count("W1") == 1
    inv.investigate_wallet("W2")  # counterparty lookup should have warmed this
    assert calls.count("W2") == 1


def _all_none_upstream(monkeypatch):
    import fetchers.taostats_client as t
    monkeypatch.setattr(t, "is_available", lambda: True)
    for name in ("get_delegation_events", "get_subnet_delegation_flow", "get_transfers", "get_account"):
        monkeypatch.setattr(t, name, lambda *a, **k: None)


def test_1675_sellers_outage_is_not_success(cache_db, monkeypatch):
    _all_none_upstream(monkeypatch)
    assert inv.investigate_subnet_sellers(82)["status"] != "success"
    assert inv._cache_get("sellers:82:50") is None


def test_1675_wallet_outage_is_not_success(cache_db, monkeypatch):
    _all_none_upstream(monkeypatch)
    assert inv.investigate_wallet("W1")["status"] != "success"
    assert inv._cache_get("wallet:W1:50") is None


def test_1675_trace_wallet_flow_outage_is_not_success(cache_db, monkeypatch):
    _all_none_upstream(monkeypatch)
    assert inv.trace_wallet_flow("W1")["status"] != "success"
    assert inv._cache_get("flow:W1::50") is None


# ---- Claim 3: StreamingResponse through add_cors_headers --------------------
# Behavioural guard on production code (the test-gap itself lives in test_issue_1670.py).

def test_1675_streaming_response_rebuild_headers():
    body = b'{"status": "success", "items": [1, 2, 3]}'

    async def _call_next(_req):
        async def gen():
            yield body[:10]
            yield body[10:]
        resp = StreamingResponse(gen(), media_type="application/json")
        resp.headers["transfer-encoding"] = "chunked"
        resp.headers.append("set-cookie", "a=1; Path=/")
        resp.headers.append("set-cookie", "b=2; Path=/")
        return resp

    scope = {"type": "http", "method": "GET", "path": "/api/registry", "headers": [],
             "query_string": b"", "client": ("127.0.0.1", 1)}
    resp = asyncio.run(add_cors_headers(Request(scope), _call_next))
    assert "transfer-encoding" not in resp.headers
    assert resp.headers["content-length"] == str(len(resp.body))
    assert resp.headers.getlist("set-cookie") == ["a=1; Path=/", "b=2; Path=/"]


# ---- Claim 4: InvestigateAskIn hygiene --------------------------------------

@pytest.mark.parametrize(
    "payload",
    [
        {"question": "   "},
        {"question": "who", "netuid": True},
        {"question": "who", "netuid": -5},
        {"question": "q" * 1001},
        {"question": "who", "wallet": "w" * 129},
    ],
    ids=["blank_question", "bool_netuid", "negative_netuid", "long_question", "long_wallet"],
)
def test_1675_ask_rejects_bad_input(payload, monkeypatch):
    from internal.investigation import routes
    monkeypatch.setattr(routes, "build_investigation_report", lambda *a, **k: {"status": "ok"})
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    with TestClient(app) as client:
        r = client.post("/api/investigate/ask", json=payload)
    assert r.status_code == 422
