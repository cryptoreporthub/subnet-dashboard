"""Input validation on investigate routes and the TaoStats client (mocked HTTP only)."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from fetchers import taostats_client as ts

VALID = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
BAD_CHECKSUM = VALID[:-1] + ("R" if VALID[-1] != "R" else "S")
BAD_INPUTS = ["", ".", "..", "../subnets?x=1", "..%2fsubnets", "%2f", "5abc#frag", BAD_CHECKSUM]
# Not used in any assertion text below except as inputs.
ECHO_MARKER = "zzmarker"


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("TAOSTATS_API_KEY", "test-key-12345")
    monkeypatch.setattr(ts, "TAOSTATS_API_KEY", "test-key-12345")
    monkeypatch.setattr(ts, "_rate_limit", lambda: None)


@pytest.fixture(scope="module", autouse=True)
def _no_network():
    """Fail any outbound HTTP for the whole module, including app startup warm jobs."""
    import httpx
    import requests

    def _blocked(*args, **kwargs):
        raise requests.ConnectionError("blocked in tests")

    def _blocked_httpx(*args, **kwargs):
        raise httpx.ConnectError("blocked in tests")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(requests, "get", _blocked)
        mp.setattr(requests.Session, "request", _blocked)
        # App startup (emergency homepage prime) reaches TaoMarketCap through httpx. Block the real
        # network transports only; TestClient uses its own in-process transport and must keep working.
        mp.setattr(httpx.HTTPTransport, "handle_request", _blocked_httpx)
        mp.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked_httpx)
        yield


@pytest.fixture(scope="module")
def client():
    from server import app

    # No `with`: entering TestClient runs the app lifespan, which starts background boot threads
    # (emergency prime, warm boot) that outlive any fixture and reach upstream hosts.
    yield TestClient(app)


@pytest.mark.parametrize("bad", BAD_INPUTS)
def test_get_account_rejects_bad_wallet(bad):
    with patch.object(ts, "requests") as req:
        with pytest.raises(ValueError):
            ts.get_account(bad)
    assert req.get.call_count == 0


@pytest.mark.parametrize("bad", ["", ".", "..", "../subnets?x=1", "%2f", "5abc#frag", BAD_CHECKSUM])
def test_wallet_args_rejected_in_events_and_transfers(bad):
    with patch.object(ts, "requests") as req:
        with pytest.raises(ValueError):
            ts.get_delegation_events(nominator=bad)
        with pytest.raises(ValueError):
            ts.get_transfers(from_wallet=bad)
        with pytest.raises(ValueError):
            ts.get_transfers(to_wallet=bad)
    assert req.get.call_count == 0


@pytest.mark.parametrize(
    "path",
    ["", "x", "/a/../b", "/a/..", "/a?x=1", "/a#f", "/a\\b", "/a%2fb", "/a b", "/a\nb"],
)
def test_api_get_rejects_bad_path(path):
    with patch.object(ts, "requests") as req:
        with pytest.raises(ValueError):
            ts._api_get(path)
    assert req.get.call_count == 0


@pytest.mark.parametrize("bad", [-1, True, "5", 1.5, None])
@pytest.mark.parametrize(
    "fn",
    [
        ts.get_subnet_identity,
        ts.get_subnet_owner,
        ts.get_subnet_delegation_flow,
        ts.get_subnet_registration_cost,
        ts.get_subnet_metrics,
    ],
)
def test_subnet_getters_reject_bad_netuid(fn, bad):
    with patch.object(ts, "requests") as req:
        with pytest.raises(ValueError):
            fn(bad)
    assert req.get.call_count == 0


def test_valid_inputs_still_reach_upstream():
    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"ok": 1}

    with patch.object(ts, "requests") as req:
        req.get.return_value = Resp()
        assert ts.get_account(VALID) == {"ok": 1}
        assert ts.get_subnet_identity(0) == {"ok": 1}
    assert req.get.call_count == 2


def _assert_clean_422(resp, raw):
    assert resp.status_code == 422
    assert raw not in resp.text
    assert '"input"' not in resp.text


@pytest.mark.parametrize("bad", ["abc", ECHO_MARKER + "..", BAD_CHECKSUM, ECHO_MARKER + "%20x"])
def test_wallet_routes_422(client, bad):
    with patch.object(ts, "requests") as req:
        _assert_clean_422(client.get(f"/api/investigate/wallet/{bad}"), bad)
        _assert_clean_422(client.get(f"/api/investigate/wallet/{bad}/flow"), bad)
        _assert_clean_422(client.get(f"/wallet/{bad}"), bad)
        _assert_clean_422(client.get(f"/api/investigate/wallet/{VALID}/flow", params={"counterparty": bad}), bad)
        _assert_clean_422(client.post("/api/investigate/ask", json={"question": "q", "wallet": bad}), bad)
    assert req.get.call_count == 0


def test_empty_counterparty_is_allowed(client):
    with patch.object(ts, "requests") as req:
        r = client.get(f"/api/investigate/wallet/{VALID}/flow", params={"counterparty": ""})
    assert r.status_code != 422
    # Observed value: the wallet lookup makes three requests: delegation events and the two transfer directions.
    assert req.get.call_count == 3


@pytest.mark.parametrize(
    "path",
    [
        "/api/investigate/subnet/-1/sellers",
        "/api/investigate/subnet/-1/owner-check",
        "/subnet/-1",
    ],
)
def test_negative_netuid_422(client, path):
    with patch.object(ts, "requests") as req:
        r = client.get(path)
    assert r.status_code == 422
    assert '"input"' not in r.text
    assert req.get.call_count == 0


def test_ask_negative_netuid_422(client):
    with patch.object(ts, "requests") as req:
        r = client.post("/api/investigate/ask", json={"question": "q", "netuid": -1})
    assert r.status_code == 422
    assert req.get.call_count == 0


def test_sn0_is_valid(client):
    with patch.object(ts, "requests"):
        assert client.get("/api/investigate/subnet/0/sellers").status_code != 422


def test_wallet_investigation_does_not_return_account_payload(monkeypatch):
    from internal.investigation import service as inv

    monkeypatch.setattr(inv, "_cached", lambda key, fn: fn())

    class Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"leaked": 1}

    with patch.object(ts, "requests") as req:
        req.get.return_value = Resp()
        out = inv._investigate_wallet(VALID)
    assert out["account"] is None
    assert "leaked" not in str(out.get("account"))
    assert not any("/account/" in c.args[0] for c in req.get.call_args_list)


def test_trace_wallet_flow_placeholder_wallets_still_work():
    from internal.investigation.service import trace_wallet_flow

    data = {
        "status": "success",
        "wallet": "5A",
        "transfers_out": [{"to": "5B", "amount": 1}],
        "delegation_events": [],
        "sells": [],
        "buys": [],
        "sell_total_tao": 0,
        "buy_total_tao": 0,
    }
    with patch("internal.investigation.service._investigate_wallet", return_value=data):
        assert trace_wallet_flow("5A", counterparty="5B", limit=10)["status"] == "success"


def test_search_does_not_suggest_unroutable_wallet_link():
    from internal.share_pages.search import global_search

    junk = "1" * 48
    assert not [r for r in global_search(junk) if "/wallet/" in str(r.get("url", r))]
    good = global_search(VALID)
    assert any("/wallet/" in str(r) for r in good)


def test_owner_check_rejects_bad_wallet_entry(client):
    with patch.object(ts, "requests") as req:
        r = client.get("/api/investigate/subnet/1/owner-check", params={"wallets": "not-a-wallet"})
        r2 = client.get("/api/investigate/subnet/1/owner-check", params={"wallets": f"{VALID},not-a-wallet"})
    assert r.status_code == 422
    assert r2.status_code == 422
    assert req.get.call_count == 0


def test_owner_check_ignores_empty_entries(client):
    with patch.object(ts, "requests"), patch(
        "internal.investigation.routes.investigate_owner_check", return_value={"status": "success"}
    ) as check:
        r = client.get("/api/investigate/subnet/1/owner-check", params={"wallets": ",, ,"})
    assert r.status_code == 200
    check.assert_called_once_with(1, [])


def test_dtao_pool_latest_rejects_negative_netuid():
    with patch.object(ts, "requests") as req:
        with pytest.raises(ValueError):
            ts.get_dtao_pool_latest(-1)
    assert req.get.call_count == 0


def test_chat_context_keeps_subnet_section_when_wallet_fails_checksum():
    from internal.simivision import chat_service

    from internal.investigation import service

    sellers = {"status": "stubbed-subnet-sellers"}
    with patch.object(service, "investigate_subnet_sellers", return_value=sellers) as subnet, patch.object(
        chat_service, "invoke_investigation_tool", return_value={"status": "success"}
    ):
        ctx = chat_service.build_investigation_context("who is selling", netuid=1, wallet=BAD_CHECKSUM)
    assert "get_subnet_sellers" in [t["tool"] for t in ctx["tools"]]
    subnet.assert_called_once_with(1)
    section = [s for s in ctx["report"]["sections"] if s["type"] == "subnet_sellers"]
    assert section and section[0]["data"] == sellers


def test_maybe_investigation_context_keeps_subnet_section_when_wallet_fails_checksum():
    from internal.investigation import service
    from internal.simivision import chat_service

    sellers = {"status": "stubbed-subnet-sellers"}
    message = f"who is selling in SN1 for wallet {BAD_CHECKSUM}"
    with patch.object(service, "investigate_subnet_sellers", return_value=sellers) as subnet, patch.object(
        chat_service, "invoke_investigation_tool", return_value={"status": "success"}
    ):
        inv = chat_service._maybe_investigation_context(message)
    assert inv is not None
    subnet.assert_called_once_with(1)
    section = [s for s in inv["report"]["sections"] if s["type"] == "subnet_sellers"]
    assert section and section[0]["data"] == sellers
