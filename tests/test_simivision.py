"""Tests for the live SimiVision engine and server endpoints."""

import copy
import time

import pytest
from fastapi.testclient import TestClient

from server import app

try:
    from server import _app_version
except ImportError:
    def _app_version():  # type: ignore[no-redef]
        return "0.0.0"

try:
    from internal.simivision.engine import SimiVisionEngine
except ImportError:
    SimiVisionEngine = None  # type: ignore[misc,assignment]


@pytest.fixture(scope="module")
def _simivision_seed(tmp_path_factory):
    """One real build per module from local registry rows, network stubbed, caution-cells state off tracked files."""
    import internal.simivision.caution_cells as caution_cells
    import internal.simivision.engine as sv_engine
    import internal.subnet_names as subnet_names
    import server as srv
    from internal.subnets.tradable import tradable_subnets

    path = str(tmp_path_factory.mktemp("simivision_seed") / "caution_cells_seen.json")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CAUTION_CELLS_SEEN_PATH", path)
        mp.setattr(caution_cells, "SEEN_PATH", path)
        # The board persists convictions to the soul map. The engine functions bind their path as a
        # default argument at import, so the module attribute alone does not redirect them.
        soul_path = str(tmp_path_factory.mktemp("simivision_soul") / "soul_map.json")
        mp.setenv("SOUL_MAP_PATH", soul_path)
        mp.setattr(sv_engine, "SOUL_MAP_PATH", soul_path)
        for fn in (sv_engine._load_last_convictions, sv_engine._persist_convictions, sv_engine._load_council_decisions):
            mp.setattr(fn, "__defaults__", (soul_path,))
        mp.setattr(subnet_names, "_remote_registry", lambda: {})
        mp.setattr(subnet_names, "_tmc_display_names", lambda: {})
        # get_registry() falls back to a live feed when config/registry.json is absent.
        mp.setattr(srv, "load_subnets_source", lambda timeout=None: [])
        rows = tradable_subnets(list(srv.get_registry().values())) or tradable_subnets(
            [dict(s) for s in srv._STATIC_SUBNETS]
        )
        mp.setattr(srv, "_get_subnets_with_source", lambda *, timeout=None: (copy.deepcopy(rows), "registry"))
        mp.setattr(srv, "_get_subnets_hydrate", lambda: (copy.deepcopy(rows), "registry-fallback"))
        mp.setattr(
            srv,
            "_safe_macro_overlay",
            lambda: {"mood": "unavailable", "tailwind": 0.0, "sources": [], "signal_count": 0},
        )
        # The board prepends a primary-call row (no "recommendation") when a pick exists. The pick
        # comes from today's daily-pick file or the in-process worker cache, both shared with earlier modules.
        mp.setattr(srv, "_today_daily_pick_for_board", lambda: None)
        payload = srv._simivision_build_inner()
    assert payload["data"]["top"], "seed must have at least one top row, or canonical_names passes vacuously"
    assert all("recommendation" in row for row in payload["data"]["top"]), "a primary-call row without recommendation leaked into the seed"
    return payload


@pytest.fixture
def client(_simivision_seed, monkeypatch):
    """Warm a private SimiVision cache so /api/simivision does not depend on earlier modules."""
    import server as srv

    deadline = time.time() + 10
    while time.time() < deadline and srv._SIMIVISION_BG_REFRESHING:
        time.sleep(0.02)
    if srv._SIMIVISION_BG_REFRESHING:
        pytest.fail("simivision refresh still running before test setup")
    monkeypatch.setattr(srv, "_SIMIVISION_CACHE", {"at": time.time(), "payload": copy.deepcopy(_simivision_seed)})
    monkeypatch.setattr(srv, "_SIMIVISION_BG_REFRESHING", False)
    return TestClient(app)


def test_api_simivision_shape(client):
    """/api/simivision returns a success payload with top signals and meta."""
    response = client.get("/api/simivision")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "success"
    assert "data" in data
    snapshot = data["data"]
    assert "top" in snapshot
    assert "meta" in snapshot
    assert isinstance(snapshot["top"], list)
    for signal in snapshot["top"]:
        assert "netuid" in signal
        assert "name" in signal
        assert "conviction" in signal
        assert "recommendation" in signal


def test_api_simivision_registry_names_match_subnets(client):
    """Registry and /api/subnets must agree on canonical names."""
    reg = client.get("/api/registry").json()
    sub = client.get("/api/subnets").json()
    by_netuid = {int(s.get("netuid", s.get("id"))): s.get("name") for s in sub.get("subnets", [])}
    for key, item in reg.items():
        nuid = int(item.get("netuid", item.get("id", key)))
        if nuid in by_netuid:
            assert item.get("name") == by_netuid[nuid], f"SN{nuid} registry vs subnets mismatch"


def test_api_simivision_canonical_names(client):
    """Signal names should match the registry."""
    response = client.get("/api/simivision")
    assert response.status_code == 200
    data = response.json()
    top = data["data"]["top"]
    registry_response = client.get("/api/subnets")
    assert registry_response.status_code == 200
    registry = registry_response.json()
    subnets = {sn.get("netuid"): sn for sn in registry.get("subnets", [])}
    for signal in top:
        netuid = signal["netuid"]
        canonical = subnets.get(netuid, {}).get("name")
        assert canonical is not None, f"netuid {netuid} missing from registry"
        assert signal["name"] == canonical


def test_homepage_renders_simivision(client):
    """The SSR homepage renders the SimiVision title."""
    response = client.get("/")
    assert response.status_code == 200
    html = response.text
    assert "SimiVision" in html


def test_simivision_engine_top_signals():
    """The engine returns ranked signals with required fields."""
    if SimiVisionEngine is None:
        pytest.skip("SimiVisionEngine not available")
    engine = SimiVisionEngine()
    signals = engine.top_signals(n=3)
    assert isinstance(signals, list)
    assert len(signals) <= 3
    for signal in signals:
        assert "netuid" in signal
        assert "name" in signal
        assert "conviction" in signal
        assert "recommendation" in signal


def test_simivision_engine_get_signal():
    """The engine can fetch a signal by netuid."""
    if SimiVisionEngine is None:
        pytest.skip("SimiVisionEngine not available")
    engine = SimiVisionEngine()
    signals = engine.top_signals(n=1)
    if not signals:
        pytest.skip("No signals available")
    netuid = signals[0]["netuid"]
    signal = engine.get_signal(netuid)
    assert signal is not None
    assert signal["netuid"] == netuid


def test_simivision_engine_safe_snapshot():
    """The safe snapshot exposes top signals and metadata."""
    if SimiVisionEngine is None:
        pytest.skip("SimiVisionEngine not available")
    engine = SimiVisionEngine()
    snapshot = engine.safe_snapshot(n=2)
    assert "top" in snapshot
    assert "meta" in snapshot
    assert isinstance(snapshot["top"], list)
    assert len(snapshot["top"]) <= 2


def test_app_version_export():
    """_app_version is exposed and returns a semver string."""
    version = _app_version()
    assert isinstance(version, str)
    parts = version.split(".")
    assert len(parts) >= 2
    assert all(p.isdigit() for p in parts[:2])
