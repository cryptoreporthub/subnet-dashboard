"""#1737: council publish feed is empty unless the universe snapshot is ok."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import internal.subnet_universe as universe
import internal.subnets.feed as feed
from internal.subnets.feed import (
    get_council_subnet_feed,
    load_pick_subnets,
    load_subnets_for_display,
    subnet_feed_meta,
)
from tests.fail_closed_testutil import LIVE_SOURCES

_TMC_ROW = {
    "netuid": 7,
    "name": "Seven",
    "price": 1.5,
    "volume": 8000,
    "source": "taomarketcap",
}
_ROWS = tuple(
    {"netuid": n, "name": f"S{n}", "price": 1.0, "volume": 9000, "source": "taomarketcap"}
    for n in (3, 4, 5)
)


def _snapshot(
    status: str,
    degraded: bool,
    *,
    rows: tuple = _ROWS,
    age_hours: float = 0.0,
) -> universe.UniverseSnapshot:
    resolved = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    netuids = tuple(int(r["netuid"]) for r in rows)
    return universe.UniverseSnapshot(
        netuids=netuids,
        rows=rows,
        resolved_at=resolved.isoformat().replace("+00:00", "Z"),
        status=status,
        degraded=degraded,
    )


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    monkeypatch.setenv("REGISTRY_PATH", str(tmp_path / "no_registry.json"))
    monkeypatch.setattr("fetchers.taomarketcap.get_all_subnets", lambda *a, **k: [])
    monkeypatch.setattr(
        feed,
        "load_subnets_source",
        lambda timeout=None: [dict(_TMC_ROW)],
    )


def test_empty_snapshot_ignores_available_tmc_rows(monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", lambda: _snapshot("ok", False, rows=()))
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows == []
    assert source == "none"
    assert source not in LIVE_SOURCES


def test_get_snapshot_raise_is_none(monkeypatch):
    def _boom():
        raise RuntimeError("snapshot unavailable")

    monkeypatch.setattr(universe, "get_snapshot", _boom)
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows == []
    assert source == "none"


@pytest.mark.parametrize("with_rows", [True, False], ids=["with-rows", "empty"])
def test_emergency_registry_is_none(monkeypatch, with_rows):
    rows = _ROWS if with_rows else ()
    monkeypatch.setattr(
        universe,
        "get_snapshot",
        lambda: _snapshot("emergency_registry", True, rows=rows),
    )
    out_rows, source = get_council_subnet_feed(timeout=0)
    assert out_rows == []
    assert source == "none"


@pytest.mark.parametrize(
    "status, degraded",
    [("degraded", True), ("ok", True), ("degraded", False)],
    ids=["status-and-flag", "flag-only", "status-only"],
)
def test_nonempty_degraded_snapshot_is_none(status, degraded, monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", lambda: _snapshot(status, degraded))
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows == []
    assert source == "none"
    assert source not in LIVE_SOURCES


def test_missing_feed_meta_source_is_none(monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", lambda: _snapshot("ok", False))
    monkeypatch.setattr(feed, "subnet_feed_meta", lambda _rows: {})
    rows, source = get_council_subnet_feed(timeout=0)
    assert [r["netuid"] for r in rows] == [3, 4, 5]
    assert source == "none"
    assert source not in LIVE_SOURCES


def test_subnet_feed_meta_exception_is_none(monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", lambda: _snapshot("ok", False))

    def _boom(_rows):
        raise RuntimeError("meta failed")

    monkeypatch.setattr(feed, "subnet_feed_meta", _boom)
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows == []
    assert source == "none"


def test_healthy_universe_snapshot_is_tagged_live(monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", lambda: _snapshot("ok", False))
    rows, source = get_council_subnet_feed(timeout=0)
    assert len(rows) == 3
    assert source == "taomarketcap"


def test_display_fallback_uses_tmc_not_registry(monkeypatch):
    monkeypatch.setattr(feed, "registry_subnet_rows", lambda: [])
    rows = load_subnets_for_display(timeout=0)
    assert rows and rows[0]["source"] == "taomarketcap"


def test_load_pick_subnets_uses_tmc_not_registry(monkeypatch):
    monkeypatch.setattr(feed, "registry_subnet_rows", lambda: [])
    rows = load_pick_subnets()
    assert rows and rows[0]["source"] == "taomarketcap"


def test_subnet_feed_meta_majority_not_one_live_row():
    rows = [{"netuid": i, "source": "taomarketcap"} for i in range(1, 129)]
    rows.append({"netuid": 129, "live": True, "source": "blockmachine"})
    meta = subnet_feed_meta(rows)
    assert meta["source"] == "taomarketcap"
