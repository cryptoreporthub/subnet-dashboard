"""Tests for canonical subnet name resolution."""

from unittest.mock import patch

import pytest

from internal.subnet_names import enrich_subnet_row, resolve_subnet_name


@pytest.fixture(autouse=True)
def _chain_names(monkeypatch):
    monkeypatch.setattr("internal.subnet_names._chain_names", lambda: {28: "gm", 40: "Bitchunk", 41: "Almanac"})





def test_refresh_stored_names():
    from internal.subnet_names import refresh_stored_names

    rows = refresh_stored_names([{"netuid": 40, "name": "Ralph"}])
    assert rows[0]["name"] != "Ralph"


def test_refresh_daily_pick_names():
    from internal.subnet_names import refresh_daily_pick_names

    payload = {
        "pick": {
            "subnet": {"netuid": 40, "name": "Ralph"},
            "final_confidence": 0.7,
        }
    }
    out = refresh_daily_pick_names(payload)
    assert out["pick"]["subnet"]["name"] != "Ralph"


def test_refresh_daily_pick_names_candidate():
    from internal.subnet_names import refresh_daily_pick_names

    payload = {
        "candidate": {
            "subnet": {"netuid": 40, "name": "Ralph"},
            "final_confidence": 0.28,
        },
        "horizon_views": {
            "views": {
                "24h": {"subnet": {"netuid": 40, "name": "Ralph"}, "conviction": 28},
            }
        },
    }
    out = refresh_daily_pick_names(payload)
    assert out["candidate"]["subnet"]["name"] != "Ralph"
    assert out["horizon_views"]["views"]["24h"]["subnet"]["name"] != "Ralph"


def test_dpick_shortlist_uses_canonical_names():
    from internal.learning.dpick_shortlist import build_deliberation_shortlist

    subnets = [
        {"netuid": 40, "name": "Ralph", "emission": 100},
        {"netuid": 41, "name": "Stale", "emission": 90},
    ]
    daily = {"pick": {"subnet": {"netuid": 40, "name": "Ralph"}, "final_confidence": 0.8, "audit": {}}}
    out = build_deliberation_shortlist(subnets, {}, daily)
    assert out["picked"]["name"] != "Ralph"
    if out["alternatives"]:
        assert out["alternatives"][0]["name"] != "Stale" or out["alternatives"][0]["netuid"] != 41




def test_pump_alert_resolves_sn28_not_lol(monkeypatch):
    from internal.learning.pump_alert import build_alert_row

    monkeypatch.setattr(
        "internal.subnet_names._chain_names",
        lambda: {28: "gm"},
    )
    row = build_alert_row(
        {"netuid": 28, "name": "LOL", "phase": "PUMPING", "composite_score": 0.75},
        {"netuid": 28, "name": "LOL", "market_cap": 60000, "price": 0.015},
    )
    assert row["name"] == "gm"
    assert "LOL" not in row["move"]


def test_resolve_bad_name_falls_back_to_sn():
    with patch("internal.subnet_names._chain_names", return_value={}):
        name = resolve_subnet_name(63, local={"63": {"name": "Unknown"}})
    assert name == "SN63"



def test_chain_name_beats_stale_row_name():
    """Rows can carry stale names; the chain name must win."""
    with patch("internal.subnet_names._chain_names", return_value={6: "Numinous"}):
        row = enrich_subnet_row(
            {"netuid": 6, "name": "Infinite Games", "source": "blockmachine"},
        )
    assert row["name"] == "Numinous"


def test_enrich_subnet_row_sets_netuid():
    row = enrich_subnet_row({"id": 8, "name": "deprecated"})
    assert row["netuid"] == 8
    assert row["name"] == "SN8" or row["name"] != "deprecated"



def test_registry_and_subnets_names_agree():
    from fastapi.testclient import TestClient
    from server import app

    client = TestClient(app)
    reg = client.get("/api/registry").json()
    sub = client.get("/api/subnets").json()
    subnets = sub.get("subnets") or []
    by_netuid = {int(s.get("netuid", s.get("id"))): s.get("name") for s in subnets}
    for key, item in reg.items():
        nuid = int(item.get("netuid", item.get("id", key)))
        if nuid in by_netuid:
            assert by_netuid[nuid] == item.get("name"), f"SN{nuid} name mismatch"


def test_mindmap_trail_refreshes_stored_names():
    from internal.learning.mindmap_aggregator import _refresh_trail_names

    rows = _refresh_trail_names([{"netuid": 40, "subnet": "Ralph", "event_type": "signal_triggered"}])
    assert rows[0]["subnet"] != "Ralph"
