"""Endpoint contract for the Subnet Dashboard API.

This is the guard the whole rebuild leans on: the app must expose every route
listed in CONTRACT, and each must respond without a server error (no 5xx) and
without being missing (no 404 for a route that should exist).

As feature slices are ported onto the FastAPI foundation (from the historical
``server_original.py``), add their routes here. A deploy should never promote a
build that regresses this contract.

Full target surface (47 routes) extracted from ``528ba62:server_original.py``;
routes not yet ported are tracked in NOT_YET_PORTED so we can see progress and
so nobody forgets them.
"""

import pytest
from fastapi.testclient import TestClient

from server import app


# (method, path, json_body) for routes that are LIVE now and must stay green.
CONTRACT = [
    ("GET", "/", None),
    ("GET", "/health", None),
    ("GET", "/version", None),
    ("GET", "/robots.txt", None),
    ("GET", "/preview/tribunal", None),
    ("GET", "/preview/k3-hold", None),
    ("GET", "/preview/k3-pump-alert", None),
    ("GET", "/preview/k3-pump-alert-scan", None),
    ("GET", "/preview/pump-desk-polish", None),
    ("GET", "/preview/pump-desk-full", None),
    ("GET", "/pump", None),
    ("GET", "/judge-council", None),
    ("GET", "/api/pump-alerts", None),
    ("GET", "/api/pump-patterns/15", None),
    ("GET", "/api/pump-patterns/active", None),
    ("GET", "/metrics", None),
    ("GET", "/api/health", None),
    ("GET", "/api/data-freshness", None),
    ("GET", "/api/ops/readiness", None),
    ("GET", "/api/ops/live", None),
    ("GET", "/api/ops/worker-peer", None),
    ("GET", "/api/ops/evidence", None),
    ("GET", "/api/ops/data-volume", None),
    ("GET", "/api/ops/ledger-health", None),
    ("GET", "/api/ops/desearch-spend", None),
    ("GET", "/api/subnet-integrations", None),
    ("GET", "/api/subnet-integrations/signals", None),
    ("GET", "/api/daily-rotation", None),
    ("GET", "/api/registry", None),
    ("GET", "/api/subnets", None),
    ("GET", "/api/subnets?status=active&sort=emission&order=desc&limit=2", None),
    ("GET", "/api/subnet/1", None),
    ("GET", "/api/summary", None),
    ("GET", "/api/stats", None),
    ("GET", "/api/soul-map", None),
    ("GET", "/api/recommendations", None),
    ("POST", "/api/mindmap/feedback", {"note": "contract-test"}),
    ("GET", "/api/mindmap/graph", None),
    ("GET", "/api/mindmap/trail", None),
    # SimiVision picks (slice 2)
    ("GET", "/api/simivision", None),
    ("GET", "/api/top-picks", None),
    ("GET", "/api/daily-pick", None),
    ("GET", "/api/daily-pick/weighed", None),
    ("GET", "/api/pick-explain/1", None),
    ("GET", "/api/top-pick/day", None),
    ("GET", "/api/top-pick/hour", None),
    # Whale Intelligence (slice 3)
    ("GET", "/api/whales/summary", None),
    ("GET", "/api/whales/dimensions", None),
    ("GET", "/api/whales/leaderboards", None),
    ("GET", "/api/whales/leaderboards/ruggers", None),
    ("GET", "/api/whales/wallet/5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", None),
    ("GET", "/api/whales/alerts", None),
    ("GET", "/api/whales/subnet/1/flow", None),
    ("GET", "/api/whales/flow-signals", None),
    ("GET", "/api/dev-radar", None),
    (
        "POST",
        "/api/whales/events",
        {
            "wallet": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
            "netuid": 1,
            "side": "buy",
            "amount_tao": 100.0,
        },
    ),
    ("POST", "/api/whales/scan", {"netuids": [1], "top_n": 1}),
    # On-chain investigation
    ("GET", "/api/investigate/subnet/82/sellers", None),
    ("GET", "/api/investigate/wallet/5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", None),
    ("GET", "/api/investigate/wallet/5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY/flow", None),
    ("GET", "/api/investigate/subnet/82/owner-check?wallets=5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", None),
    ("POST", "/api/investigate/ask", {"question": "Who is selling subnet 82?"}),
    # Council / judges (slice 4)
    ("GET", "/api/judges", None),
    ("GET", "/api/judges/1", None),
    ("GET", "/api/judges/oracle/postmortems", None),
    ("GET", "/api/paper-portfolio", None),
    ("GET", "/api/portfolios", None),
    ("GET", "/api/judge-scorecard", None),
    ("GET", "/api/postmortems", None),
    ("GET", "/api/postmortems/oracle", None),
    ("GET", "/api/council", None),
    # Learning loop read APIs (slice 5)
    ("GET", "/api/mindmap/summary", None),
    ("GET", "/api/message-intel", None),
    ("GET", "/api/message-intel/status", None),
    ("GET", "/api/message-intel/social", None),
    ("GET", "/api/message-intel/authors", None),
    ("GET", "/api/message-intel/topics", None),
    ("GET", "/api/learning/health", None),
    ("GET", "/api/learning/stats", None),
    ("GET", "/api/story-strip", None),
    ("GET", "/api/learning-metrics", None),
    ("GET", "/api/predictions", None),
    ("GET", "/api/predictions/resolved", None),
    ("GET", "/api/predictions/resolver", None),
    # Ruggers watchlist facade (slice 4b — backward-compat over whales)
    ("GET", "/api/ruggers/summary", None),
    ("GET", "/api/ruggers/watchlist", None),
    ("GET", "/api/ruggers/watchlist/5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", None),
    ("GET", "/api/ruggers/alerts", None),
    ("GET", "/api/ruggers/subnet/1", None),
    (
        "POST",
        "/api/ruggers/events",
        {
            "wallet": "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY",
            "netuid": 1,
            "side": "buy",
            "amount_tao": 100.0,
        },
    ),
    ("POST", "/api/ruggers/scan", {"netuids": [1], "top_n": 1}),
    # Technical indicators (slice 7)
    ("GET", "/api/indicators-convergence", None),
    # Learning loop write APIs (slice 6)
    (
        "POST",
        "/api/feedback",
        {
            "subnet_id": 1,
            "recommendation": "quant",
            "actual_performance": {"correct_prediction": True},
        },
    ),
    ("POST", "/api/learning/trigger", None),
    ("POST", "/api/learning/rebalance-weights", None),
    ("POST", "/api/learning/backfill-expert-attribution", None),
    ("POST", "/api/predictions/resolver/run", None),
    ("POST", "/api/learning/pump-lead/recover", None),
    ("GET", "/api/learning/pump-lead/train-status", None),
    ("POST", "/api/learning/pump-lead/train", None),
    # Scenario memory + pick history (slice 8)
    ("GET", "/api/scenario-memory", None),
    (
        "POST",
        "/api/scenario-memory",
        {"name": "contract-test", "features": {"avg_change_24h": 1.0}},
    ),
    ("GET", "/api/pick-history", None),
    # Oracle snapshot stub (slice 9)
    ("GET", "/api/oracle", None),
    # Pump analytics + price tracking (slice 10b)
    ("GET", "/api/pump-analytics", None),
    ("GET", "/api/price-tracking/baselines", None),
    ("GET", "/api/price-tracking/outcomes", None),
    ("GET", "/api/backtest", None),
    ("GET", "/api/formula-lineage", None),
    ("GET", "/api/formula-lineage/dark_horse", None),
    ("GET", "/api/formula-lineage/dark_horse/evolution", None),
    ("GET", "/api/market-drivers", None),
    ("GET", "/api/market-drivers/1", None),
    ("GET", "/api/mindmap/story-path", None),
    ("GET", "/api/predictions/capsule/test-id", None),
    ("GET", "/api/predictions/capsule/test-id/og.svg", None),
    ("GET", "/api/predictions/capsule/test-id/og.png", None),
    ("GET", "/share/call/test-id", None),
    ("GET", "/listener", None),
    ("GET", "/subnetsummer", None),
    ("GET", "/subnet/1", None),
    ("GET", "/wallet/5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY", None),
    ("GET", "/api/search?q=1", None),
    ("GET", "/api/report/1", None),
    # Rotation tracker (slice 10a)
    ("GET", "/api/rotation-tracker", None),
    # Freshness + weights (slice 11)
    ("GET", "/api/freshness", None),
    ("GET", "/api/council/weights", None),
    ("GET", "/api/weights", None),
    # SimiVision chat (slice 13)
    ("POST", "/api/simivision/chat", {"message": "contract-test ping"}),
    # Resolve + rotation tokens (slice 14a)
    ("GET", "/api/rotation-tokens", None),
    # Signal pipeline (Phase L slice 1)
    ("GET", "/api/signals", None),
    ("GET", "/api/signals/summary", None),
    ("GET", "/api/alerts", None),
    ("POST", "/api/alerts", {"alert_type": "manual", "message": "contract", "severity": "info"}),
    # Phase N calibration / retrain
    ("GET", "/api/calibration/status", None),
    ("POST", "/api/calibration/retrain", {"dry_run": True, "async": False}),
    # Phase O conviction-threshold alerts (O1)
    ("GET", "/api/conviction-alerts/status", None),
    ("POST", "/api/conviction-alerts/notify", {}),
    # §17.F1 watchlist
    ("GET", "/api/watchlist", None),
    ("PUT", "/api/watchlist", {"netuids": []}),
    # §17.F3 paper portfolio (council vs hold TAO)
    ("GET", "/api/portfolio/status", None),
    # §17.F4 weekly letter
    ("GET", "/api/letter/weekly", None),
    # §17.F4b daily recap
    ("GET", "/api/letter/daily", None),
    ("GET", "/api/letter/brain", None),
    # Phase O TAO Signal Hub
    ("GET", "/api/signal-hub/status", None),
    ("GET", "/api/signal-hub/signals", None),
    # Cockpit SSE live hydration (C2)
    ("GET", "/api/cockpit/stream?once=1", None),
]


# Remaining routes from the historical FastAPI monolith, to be ported in later
# slices. Kept here as a visible checklist (NOT asserted yet).
NOT_YET_PORTED = [
]


_OFFLINE_SUBNETS = [
    {
        "netuid": 0,
        "name": "Root",
        "symbol": "TAO",
        "price": 1.0,
        "price_change_24h": None,
        "price_change_7d": None,
        "price_change_30d": None,
        "emission": 0.0,
        "volume": 250000.0,
        "market_cap": 10000000.0,
        "status": "active",
    },
    {
        "netuid": 1,
        "name": "Apex",
        "symbol": "APX",
        "price": 0.05,
        "price_change_24h": 2.4,
        "price_change_7d": 5.1,
        "price_change_30d": None,
        "emission": 1.5,
        "volume": 50000.0,
        "market_cap": 1000000.0,
        "status": "active",
    },
]


@pytest.fixture(scope="module")
def client():
    import fetchers.taomarketcap as tmc

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tmc, "_get_all_subnets_tao", lambda: [dict(r) for r in _OFFLINE_SUBNETS])
        with TestClient(app) as c:
            yield c


def _collect_registered_routes():
    """Collect (method, path) pairs from the app and any included routers."""
    registered = set()
    stack = list(app.routes)
    while stack:
        route = stack.pop()
        methods = getattr(route, "methods", set()) or set()
        path = getattr(route, "path", None)
        if path:
            for method in methods:
                registered.add((method, path))
        original = getattr(route, "original_router", None)
        if original is not None:
            stack.extend(original.routes)
    return registered


def _path_matches(contract_path: str, registered_path: str) -> bool:
    if contract_path == registered_path:
        return True
    contract_parts = contract_path.strip("/").split("/")
    registered_parts = registered_path.strip("/").split("/")
    if len(contract_parts) != len(registered_parts):
        return False
    return all(
        part.startswith("{") and part.endswith("}")
        or contract_part == part
        for contract_part, part in zip(contract_parts, registered_parts)
    )


@pytest.mark.parametrize("method,path,body", CONTRACT, ids=[f"{m} {p}" for m, p, _ in CONTRACT])
def test_contract_route_ok(client, method, path, body):
    if method == "GET":
        resp = client.get(path)
    elif method == "POST":
        resp = client.post(path, json=body)
    elif method == "PUT":
        resp = client.put(path, json=body)
    else:
        raise AssertionError(f"Unsupported method {method}")

    # Route must exist (not 404) and must not error (no 5xx).
    if path == "/api/ops/worker-peer" and resp.status_code == 404:
        # ponytail: web machine returns 404 so flycast misroutes do not recurse peer probes.
        assert resp.status_code < 500
        return
    assert resp.status_code != 404, f"{method} {path} is missing (404)"
    assert resp.status_code < 500, f"{method} {path} returned {resp.status_code}"
    allowed = {200}
    if method == "POST" and path == "/api/alerts":
        allowed.add(201)
    if method == "POST" and path == "/api/calibration/retrain":
        # Fail closed: CALIBRATION_ADMIN_TOKEN is unset here, so retrain must refuse.
        allowed = {403}
    assert resp.status_code in allowed, (
        f"{method} {path} returned {resp.status_code}, expected one of {sorted(allowed)}"
    )


def test_registered_routes_cover_contract():
    """Every GET/POST path in CONTRACT is actually registered on the app."""
    registered = _collect_registered_routes()
    for method, path, _ in CONTRACT:
        bare = path.split("?", 1)[0]
        candidates = {bare}
        template = bare.rsplit("/", 1)
        if template[-1].isdigit():
            candidates.add(template[0] + "/{subnet_id}")

        matched = any(
            reg_method == method and _path_matches(candidate, reg_path)
            for candidate in candidates
            for reg_method, reg_path in registered
        )
        assert matched, f"{method} {bare} not registered on app"
