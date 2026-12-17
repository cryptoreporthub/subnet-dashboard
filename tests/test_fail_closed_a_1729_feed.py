"""#1729 test 7 (feed side): a degraded universe snapshot is not labelled as a live feed."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import internal.subnet_universe as universe
from internal.subnets.feed import get_council_subnet_feed
from tests.fail_closed_testutil import LIVE_SOURCES

_ROWS = tuple(
    {"netuid": n, "name": f"S{n}", "price": 1.0, "volume": 9000, "source": "taomarketcap"}
    for n in (3, 4, 5)
)


def _snapshot(status: str, degraded: bool, age_hours: float = 0.0) -> universe.UniverseSnapshot:
    resolved = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    return universe.UniverseSnapshot(
        netuids=(3, 4, 5),
        rows=_ROWS,
        resolved_at=resolved.isoformat().replace("+00:00", "Z"),
        status=status,
        degraded=degraded,
    )


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    monkeypatch.setenv("REGISTRY_PATH", str(tmp_path / "no_registry.json"))
    monkeypatch.setattr("fetchers.taomarketcap.get_all_subnets", lambda *a, **k: [])


def test_healthy_universe_snapshot_is_tagged_live(monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", lambda: _snapshot("ok", False))
    rows, source = get_council_subnet_feed(timeout=0)
    assert len(rows) == 3
    assert source in LIVE_SOURCES


@pytest.mark.parametrize(
    "status, degraded",
    [("degraded", True), ("ok", True), ("degraded", False)],
    ids=["status-and-flag", "flag-only", "status-only"],
)
def test_degraded_universe_snapshot_is_not_tagged_live(status, degraded, monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", lambda: _snapshot(status, degraded, age_hours=40))
    _rows, source = get_council_subnet_feed(timeout=0)
    assert source not in LIVE_SOURCES


def test_empty_degraded_snapshot_fallback_is_labelled_registry(monkeypatch):
    """Gemini/Replit: no rows but degraded flag must tag load_subnets_source fallback as registry."""
    snap = universe.UniverseSnapshot(
        netuids=(),
        rows=(),
        resolved_at="",
        status="degraded",
        degraded=True,
    )
    monkeypatch.setattr(universe, "get_snapshot", lambda: snap)
    tmc_row = {
        "netuid": 1,
        "name": "One",
        "price": 1.0,
        "volume": 1.0,
        "source": "taomarketcap",
    }
    monkeypatch.setattr("fetchers.taomarketcap.get_all_subnets", lambda *a, **k: [dict(tmc_row)])
    rows, source = get_council_subnet_feed(timeout=0)
    assert len(rows) == 1
    assert rows[0].get("source") == "taomarketcap"
    assert source == "registry"


@pytest.mark.parametrize("status", ["degraded", "emergency_registry"])
def test_empty_snapshot_preserves_degraded_fallback_registry(status, monkeypatch):
    snap = universe.UniverseSnapshot(
        netuids=(),
        rows=(),
        resolved_at="",
        status=status,
        degraded=True,
    )
    monkeypatch.setattr(universe, "get_snapshot", lambda: snap)
    tmc_row = {
        "netuid": 2,
        "name": "Two",
        "price": 2.0,
        "volume": 2.0,
        "source": "taomarketcap",
    }
    monkeypatch.setattr("fetchers.taomarketcap.get_all_subnets", lambda *a, **k: [dict(tmc_row)])
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows
    assert source == "registry"
