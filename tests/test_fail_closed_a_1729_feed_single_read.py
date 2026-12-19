"""#1737: council feed reads the universe snapshot once and does not follow fallbacks."""

from __future__ import annotations

import internal.subnet_universe as universe
import internal.subnets.feed as feed
from internal.subnets.feed import get_council_subnet_feed
from tests.fail_closed_testutil import LIVE_SOURCES

_ROWS = tuple(
    {"netuid": n, "name": f"S{n}", "price": 1.0, "volume": 9000, "source": "taomarketcap"}
    for n in (3, 4, 5)
)
_FALLBACK = {"netuid": 9, "name": "TMC", "price": 1.0, "volume": 1, "source": "taomarketcap"}


def _snapshot(status: str, degraded: bool, *, rows: tuple = _ROWS) -> universe.UniverseSnapshot:
    return universe.UniverseSnapshot(
        netuids=tuple(int(r["netuid"]) for r in rows),
        rows=rows,
        resolved_at="2026-12-16T00:00:00Z",
        status=status,
        degraded=degraded,
    )


def _stub(monkeypatch, snapshots):
    reads = []

    def _get_snapshot():
        reads.append(1)
        return snapshots[min(len(reads), len(snapshots)) - 1]

    monkeypatch.setattr(universe, "get_snapshot", _get_snapshot)
    monkeypatch.setattr(feed, "load_subnets_source", lambda timeout=None: [dict(_FALLBACK)])
    return reads


def test_empty_snapshot_reads_once_and_stays_non_live(monkeypatch, tmp_path):
    monkeypatch.setenv("REGISTRY_PATH", str(tmp_path / "no_registry.json"))
    reads = _stub(monkeypatch, [_snapshot("emergency_registry", True, rows=())])
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows == []
    assert source == "none"
    assert source not in LIVE_SOURCES
    assert len(reads) == 1


def test_degraded_snapshot_reads_once_and_stays_non_live(monkeypatch, tmp_path):
    monkeypatch.setenv("REGISTRY_PATH", str(tmp_path / "no_registry.json"))
    reads = _stub(monkeypatch, [_snapshot("degraded", True), _snapshot("ok", False)])
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows == []
    assert source == "none"
    assert source not in LIVE_SOURCES
    assert len(reads) == 1


def test_healthy_snapshot_is_read_once(monkeypatch):
    reads = _stub(monkeypatch, [_snapshot("ok", False)])
    rows, source = get_council_subnet_feed(timeout=0)
    assert rows and source in LIVE_SOURCES
    assert len(reads) == 1
