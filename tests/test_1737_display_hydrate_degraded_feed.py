"""#1737: display/read paths use hydrate when publish snapshot is unusable."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import internal.subnet_universe as universe
import internal.subnets.feed as feed
from internal.analytics.market_drivers import build_driver_card_for_netuid
from internal.analytics.report import build_subnet_report
from internal.subnets.feed import get_council_subnet_feed
from server import _build_index_context, app

_TMC_ROW = {
    "netuid": 7,
    "name": "Seven",
    "price": 1.5,
    "volume": 8000,
    "source": "taomarketcap",
    "price_change_24h": 2.1,
    "apy": 12.0,
    "emission": 1.0,
}


def _degraded_empty_snapshot() -> universe.UniverseSnapshot:
    resolved = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return universe.UniverseSnapshot(
        netuids=(),
        rows=(),
        resolved_at=resolved,
        status="degraded",
        degraded=True,
    )


@pytest.fixture
def degraded_publish_live_display(monkeypatch):
    """Publish feed is none; display loaders still get TMC rows."""
    monkeypatch.setattr(universe, "get_snapshot", _degraded_empty_snapshot)
    monkeypatch.setattr(feed, "load_subnets_snapshot_rows", lambda: [])
    monkeypatch.setattr(
        feed,
        "load_subnets_source",
        lambda timeout=None: [dict(_TMC_ROW)],
    )
    monkeypatch.setattr(feed, "registry_subnet_rows", lambda: [])


def test_publish_feed_still_empty_on_degraded_snapshot(degraded_publish_live_display):
    rows, source = get_council_subnet_feed()
    assert rows == []
    assert source == "none"


def test_oracle_populated_when_display_has_tmc(degraded_publish_live_display, monkeypatch):
    monkeypatch.setattr(
        "internal.analytics.backtest.run_backtest",
        lambda limit=500: {"history": []},
    )
    with TestClient(app) as client:
        body = client.get("/api/oracle").json()
    assert body.get("data")
    assert any(r.get("netuid") == 7 for r in body["data"])


def test_build_subnet_report_finds_row(degraded_publish_live_display, monkeypatch):
    monkeypatch.setattr(
        "internal.analytics.report.run_backtest",
        lambda limit=500: {"history": []},
    )
    out = build_subnet_report(7)
    assert out.get("status") == "success"
    assert out.get("netuid") == 7


def test_build_driver_card_success(degraded_publish_live_display):
    out = build_driver_card_for_netuid(7)
    assert out.get("status") == "success"
    assert out.get("netuid") == 7


def test_pick_explain_not_not_found(degraded_publish_live_display):
    with TestClient(app) as client:
        body = client.get("/api/pick-explain/7").json()
    assert body.get("status") != "not_found"
    assert body.get("netuid") == 7


def test_index_context_keeps_display_subnets(degraded_publish_live_display, monkeypatch):
    monkeypatch.setattr(
        "internal.learning.dashboard_context.default_learning_dashboard_context",
        lambda: {"hour_picks": [], "day_picks": [], "daily_pick": {}},
    )
    monkeypatch.setattr(
        "internal.learning.dashboard_context._mindmap_summary",
        lambda: {},
    )
    monkeypatch.setattr(
        "internal.learning.dashboard_context._learning_stats",
        lambda: {},
    )
    monkeypatch.setattr(
        "internal.learning.dashboard_context._learning_metrics",
        lambda: {},
    )
    monkeypatch.setattr(
        "internal.learning.dashboard_context._predictions_panel",
        lambda: {},
    )
    monkeypatch.setattr(
        "internal.learning.dashboard_context._rotation_panel",
        lambda _s: {"patterns": []},
    )
    ctx = _build_index_context(None)  # type: ignore[arg-type]
    netuids = [s.get("netuid") for s in ctx.get("subnets") or []]
    assert 7 in netuids


def test_homepage_hour_picks_empty_when_publish_feed_none(degraded_publish_live_display, monkeypatch):
    import server as srv

    monkeypatch.setattr(srv, "_PICKS_ENGINE", True)
    recorded = []
    monkeypatch.setattr(
        srv,
        "_record_pick_in_learning_loop",
        lambda *a, **k: recorded.append(1),
    )
    from internal.learning.dashboard_context import build_learning_dashboard_context

    display, dsrc = srv._display_subnets()
    publish, psrc = srv._get_subnets_with_source()
    assert publish == []
    assert psrc == "none"
    assert display
    mc = {"tao_change_24h": srv._market_mood_proxy(display)}
    ctx = build_learning_dashboard_context(
        display,
        mc,
        feed_source=dsrc,
        hour_pick_subnets=publish,
        hour_pick_feed_source=psrc,
    )
    assert ctx.get("hour_picks") == []
    assert recorded == []