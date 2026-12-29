import json
import os
import tempfile

import pytest

from internal import freshness


def test_source_freshness_detects_staleness():
    info = freshness.source_freshness(
        "/tmp/does-not-exist.json",
        threshold_seconds=1,
        embedded_updated_at="2000-01-01T00:00:00+00:00",
    )
    assert info["is_stale"] is True
    assert info["age_seconds"] is not None
    assert info["age_seconds"] > 0


def test_source_freshness_detects_freshness():
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        f.write('{}')
        path = f.name
    try:
        info = freshness.source_freshness(path, threshold_seconds=3600)
        assert info["is_stale"] is False
    finally:
        os.unlink(path)


def test_merge_remote_registry_preserves_local_fields(tmp_path):
    registry = {
        "0": {
            "id": 0,
            "name": "Root",
            "status": "active",
            "last_updated": "2026-06-10T00:00:00+00:00",
            "emission": 3.0,
            "social_mentions": 2000,
            "is_overvalued": True,
            "description": "old",
        }
    }
    local_path = tmp_path / "registry.json"
    local_path.write_text(json.dumps(registry))

    remote = {
        "0": {
            "name": "Old Root",
            "description": "new",
            "owner": "owner-key",
        },
        "145": {"name": "Old name"},
    }
    remote_path = tmp_path / "remote.json"
    remote_path.write_text(json.dumps(remote))

    result = freshness.merge_remote_registry(
        registry_path=str(local_path), remote_url=f"file://{remote_path}"
    )
    assert result["ok"] is True
    merged = json.loads(local_path.read_text())
    assert (merged["0"]["name"], merged["145"]["name"]) == ("Root", "SN145")
    assert merged["0"]["description"] == "new"
    assert merged["0"]["owner"] == "owner-key"
    assert merged["0"]["emission"] == 3.0
    assert merged["0"]["social_mentions"] == 2000


def test_merge_ladder_names_into_registry(tmp_path, monkeypatch):
    registry = {
        "99": {
            "id": 99,
            "name": "Old Label",
            "status": "active",
            "last_updated": "2026-06-10T00:00:00+00:00",
        }
    }
    local_path = tmp_path / "registry.json"
    local_path.write_text(json.dumps(registry))

    ladder = {
        "subnets": {
            "99": {
                "netuid": 99,
                "name": "Live Desk Name",
                "phase": "PUMPING",
            }
        }
    }
    monkeypatch.setattr("internal.pump.state.load_state", lambda path=None: ladder)
    monkeypatch.setattr(
        "internal.subnet_names._load_name_overrides",
        lambda: {},
    )

    result = freshness.merge_ladder_names_into_registry(str(local_path))
    assert result["ok"] is True
    assert result["updated_count"] == 1
    merged = json.loads(local_path.read_text())
    assert merged["99"]["name"] == "Live Desk Name"


def test_watchlist_freshness_detects_staleness():
    info = freshness.watchlist_freshness("/tmp/does-not-exist-watchlist.json")
    assert info["is_stale"] is True
    assert info["age_seconds"] is None
    assert info["last_updated"] is None


def test_watchlist_refresh_updates_timestamps(tmp_path):
    watchlist = {
        "protocols": {
            "HYPE": {
                "symbol": "HYPE",
                "name": "Hyperliquid",
                "category": "DeFi / Perpetuals",
                "price": 18.75,
                "change_24h": 0.089,
                "mentions": 2100,
                "tags": ["defi", "perps", "l1"],
                "url": "https://hyperliquid.xyz",
                "description": "High-performance L1 for perpetuals.",
            }
        }
    }
    local_path = tmp_path / "watchlist.json"
    local_path.write_text(json.dumps(watchlist))

    result = freshness.refresh_watchlist(str(local_path))
    assert result["ok"] is True
    assert result["protocol_count"] == 1

    merged = json.loads(local_path.read_text())
    assert "last_updated" in merged
    assert "last_updated" in merged["protocols"]["HYPE"]
