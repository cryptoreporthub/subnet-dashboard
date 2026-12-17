"""#1737: display/read paths use hydrate when publish snapshot is unusable."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import internal.subnet_universe as universe
import internal.subnets.feed as feed
from internal.analytics.market_drivers import build_driver_card_for_netuid
from internal.analytics.report import build_subnet_report
from internal.council.daily_pick_engine import is_servable_today_pick
from internal.subnets.feed import get_council_subnet_feed
from server import _build_index_context, _read_shell_daily_pick, app
from tests.fail_closed_testutil import install_daily_picks, published_row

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


def _ok_publish_snapshot() -> universe.UniverseSnapshot:
    resolved = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return universe.UniverseSnapshot(
        netuids=(7,),
        rows=(dict(_TMC_ROW),),
        resolved_at=resolved,
        status="ok",
        degraded=False,
    )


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
    import server as srv

    monkeypatch.setattr(srv, "_PICKS_ENGINE", True)
    recorded = []
    monkeypatch.setattr(
        srv,
        "_record_pick_in_learning_loop",
        lambda *a, **k: recorded.append(1),
    )
    ctx = _build_index_context(None)  # type: ignore[arg-type]
    netuids = [s.get("netuid") for s in ctx.get("subnets") or []]
    assert 7 in netuids
    assert ctx.get("hour_picks") == []
    assert recorded == []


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


def test_stored_daily_long_hidden_when_publish_feed_none(
    degraded_publish_live_display, tmp_path, monkeypatch
):
    from internal.council.daily_pick_engine import get_today_pick_readonly

    install_daily_picks(tmp_path, monkeypatch, [published_row()])
    rows, source = get_council_subnet_feed()
    assert rows == [] and source == "none"
    out = get_today_pick_readonly()
    assert str(out.get("action", "")).upper() == "HOLD"
    assert out.get("pick") is None
    assert out.get("candidate") is None
    assert out.get("reason") == "publish feed unavailable"
    assert out.get("hold_kind") == "data"
    assert out.get("persisted") is False
    hero = _read_shell_daily_pick()
    assert not hero or str(hero.get("action", "")).upper() == "HOLD"
    with TestClient(app) as client:
        body = client.get("/api/daily-pick").json()
    assert str(body.get("action", "")).upper() == "HOLD"
    assert body.get("pick") is None


def test_get_or_create_keeps_stored_long_when_feed_unusable(
    degraded_publish_live_display, tmp_path, monkeypatch
):
    import json
    from datetime import datetime, timezone

    from internal.council.daily_pick_engine import get_or_create_today_pick

    morning = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    row = published_row()
    row["build_started_at"] = morning
    path = install_daily_picks(tmp_path, monkeypatch, [row])
    before = path.read_bytes()
    get_or_create_today_pick([], {}, feed_source="none")
    assert path.read_bytes() == before
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert str(stored[0].get("action", "")).upper() == "LONG"
    assert stored[0].get("pick", {}).get("subnet", {}).get("netuid") == 7


def test_is_servable_today_pick_false_when_publish_feed_none(
    degraded_publish_live_display,
):
    assert is_servable_today_pick(published_row()) is False


def test_is_servable_today_pick_true_when_publish_snapshot_ok(monkeypatch):
    monkeypatch.setattr(universe, "get_snapshot", _ok_publish_snapshot)
    assert is_servable_today_pick(published_row()) is True


def test_stored_daily_long_served_when_publish_snapshot_ok(tmp_path, monkeypatch):
    from internal.council.daily_pick_engine import get_today_pick_readonly

    monkeypatch.setattr(universe, "get_snapshot", _ok_publish_snapshot)
    install_daily_picks(tmp_path, monkeypatch, [published_row()])
    rows, source = get_council_subnet_feed()
    assert rows and source == "taomarketcap"
    out = get_today_pick_readonly()
    assert out.get("pick", {}).get("subnet", {}).get("netuid") == 7
