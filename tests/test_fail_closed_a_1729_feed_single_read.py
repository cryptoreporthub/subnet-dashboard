"""#1729: served rows and their degraded status come from ONE universe snapshot read."""

from __future__ import annotations

import internal.subnet_universe as universe
from internal.subnets.feed import get_council_subnet_feed
from tests.fail_closed_testutil import LIVE_SOURCES

_ROWS = tuple(
    {"netuid": n, "name": f"S{n}", "price": 1.0, "volume": 9000, "source": "taomarketcap"}
    for n in (3, 4, 5)
)


def _snapshot(status: str, degraded: bool) -> universe.UniverseSnapshot:
    return universe.UniverseSnapshot(
        netuids=(3, 4, 5),
        rows=_ROWS,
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
    return reads


def test_snapshot_recovering_between_reads_is_still_tagged_registry(monkeypatch, tmp_path):
    monkeypatch.setenv("REGISTRY_PATH", str(tmp_path / "no_registry.json"))
    monkeypatch.setattr("fetchers.taomarketcap.get_all_subnets", lambda *a, **k: [])
    reads = _stub(monkeypatch, [_snapshot("degraded", True), _snapshot("ok", False)])
    rows, source = get_council_subnet_feed(timeout=0)
    assert len(rows) == 3
    assert source == "registry"
    assert source not in LIVE_SOURCES
    assert len(reads) == 1


def test_healthy_snapshot_is_read_once(monkeypatch):
    reads = _stub(monkeypatch, [_snapshot("ok", False)])
    _rows, source = get_council_subnet_feed(timeout=0)
    assert source in LIVE_SOURCES
    assert len(reads) == 1
