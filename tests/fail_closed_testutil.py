"""Shared fixtures for the #1729 fail-closed-A tests.

``live_feed_kwargs`` exists so a test that isolates one blocker (audit, price,
direction) can pass a live ``feed_source`` after the fix without raising
``TypeError`` on the base, where the kwarg does not exist yet. On the base the
test then fails on its own assertion instead of on the signature.
"""

from __future__ import annotations

import copy
import inspect
import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List

LIVE_SOURCE = "taomarketcap"
LIVE_SOURCES = ("blockmachine", "taomarketcap", "taostats", "live")
BAD_SOURCES = (None, "", "registry", "static-fallback", "none", "unknown", "error")

SUBNETS: List[Dict[str, Any]] = [
    {
        "netuid": 7,
        "name": "Seven",
        "symbol": "SN7",
        "price": 1.5,
        "volume": 8000,
        "emission": 2.0,
        "price_change_24h": 1.0,
    },
]


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def live_feed_kwargs(fn: Callable[..., Any], source: Any = LIVE_SOURCE) -> Dict[str, Any]:
    """``{"feed_source": source}`` when ``fn`` accepts it, else ``{}`` (base)."""
    return {"feed_source": source} if "feed_source" in inspect.signature(fn).parameters else {}


def valid_pick(**overrides: Any) -> Dict[str, Any]:
    """A pick that passes every #1729 rule: approved, tradable, priced, bullish, above gate."""
    pick: Dict[str, Any] = {
        "subnet": {"netuid": 7, "name": "Seven", "symbol": "SN7"},
        "score": 80.0,
        "confidence": 0.8,
        "final_confidence": 0.8,
        "action": "long",
        "audit": {"approved": True, "concerns": [], "adjusted_confidence": 0.8},
        "prediction": {"statement": "test", "reference_price": 1.5},
        "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 2.0},
        "scenario_tags": {},
        "expert_contributions": {},
        "reasons": [],
    }
    pick.update(copy.deepcopy(overrides))
    return pick


def published_row(pick: Dict[str, Any] | None = None, **extra: Any) -> Dict[str, Any]:
    """A persisted LONG row for today, stamped with a live ``feed_source``. Pass ``feed_source=None`` for a legacy row."""
    row: Dict[str, Any] = {
        "status": "ok",
        "date": today(),
        "timestamp_utc": "2099-01-01T00:00:00Z",
        "action": "long",
        "pick": valid_pick() if pick is None else pick,
        "candidate": None,
        "reason": None,
        "feed_source": LIVE_SOURCE,
        "build_started_at": "2099-01-01T00:00:00Z",
    }
    row.update(extra)
    return row


def hold_row(candidate: Dict[str, Any] | None = None, **extra: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "status": "ok",
        "date": today(),
        "timestamp_utc": "2099-01-01T00:00:00Z",
        "action": "HOLD",
        "pick": None,
        "candidate": candidate,
        "reason": "held",
        "build_started_at": "2099-01-01T00:00:00Z",
    }
    row.update(extra)
    return row


def priced_council_rows(n: int = 120) -> List[Dict[str, Any]]:
    """Enough priced live rows for signal-pipeline tests that need a full universe."""
    return [
        {
            "netuid": i,
            "name": f"SN{i}",
            "symbol": f"S{i}",
            "price": 1.0,
            "price_change_24h": 1.0,
            "volume": 1000.0,
            "emission": 1.0,
        }
        for i in range(1, n + 1)
    ]


def stub_ok_council_publish_feed(
    monkeypatch, rows: List[Dict[str, Any]] | None = None, source: str = LIVE_SOURCE
) -> None:
    """Council snapshot is healthy so servable LONG rows can be read in tests."""
    data = copy.deepcopy(rows if rows is not None else SUBNETS)

    def _feed(timeout=None):
        return data, source

    monkeypatch.setattr("internal.subnets.feed.get_council_subnet_feed", _feed)


def clear_homepage_html_cache() -> None:
    """Drop leftover GET / shell HTML so later tests are not served a prior fixture page."""
    import server as srv

    srv._HOMEPAGE_HTML_CACHE["html"] = None
    srv._HOMEPAGE_HTML_CACHE["at"] = 0.0


def install_daily_picks(tmp_path, monkeypatch, rows: List[Dict[str, Any]] | None = None):
    """Point every daily_picks.json reader at a tmp file and seed it."""
    import internal.council.daily_pick_engine as engine

    path = tmp_path / "daily_picks.json"
    if rows is not None:
        path.write_text(json.dumps(rows), encoding="utf-8")
    monkeypatch.setenv("DAILY_PICKS_PATH", str(path))
    monkeypatch.setattr(engine, "DAILY_PICKS_PATH", str(path))
    return path


def stub_daily_engine(monkeypatch, pick: Dict[str, Any]) -> Dict[str, List[Any]]:
    """Stub scoring and learning writes around ``get_or_create_today_pick``.

    Returns the calls the learning loop received, keyed ``pick`` / ``hold`` / ``select``.
    """
    import internal.council.daily_pick_engine as engine

    calls: Dict[str, List[Any]] = {"pick": [], "hold": [], "select": []}

    def select(*_a, **_k):
        calls["select"].append(1)
        return copy.deepcopy(pick)

    monkeypatch.setattr(engine, "select_daily_pick", select)
    monkeypatch.setattr(engine, "classify_regime", lambda _ctx: "test")
    monkeypatch.setattr(engine, "get_rotation_summary", lambda _subnets: {})
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_pick_prediction",
        lambda *a, **k: calls["pick"].append((a, k)),
    )
    monkeypatch.setattr(
        "internal.learning.prediction_loop.record_hold_decision",
        lambda *a, **k: calls["hold"].append(k),
    )
    return calls


def stub_hourly_scoring(
    monkeypatch,
    *,
    confidence: float = 0.8,
    approved: bool = True,
    price: Any = 1.5,
    signal_impact: Any = "bullish",
) -> None:
    """Make ``select_hourly_pick`` deterministic. The audit verdict is the only moving part."""
    from internal.council.hourly_pick import clear_hourly_pick_cache

    clear_hourly_pick_cache()
    impact = (
        {"net_direction": "bullish", "net_predicted_pct": 2.0}
        if signal_impact == "bullish"
        else signal_impact
    )
    monkeypatch.setattr(
        "internal.council.hourly_pick.score_subnet_for_hour",
        lambda sn, ctx: {
            "total_score": 80.0,
            "confidence": confidence,
            "expert_contributions": {},
            "scenario_tags": {},
        },
    )
    monkeypatch.setattr(
        "internal.council.hourly_pick.audit_daily_pick",
        lambda candidate, subnets: {
            "approved": approved,
            "concerns": [] if approved else ["stub: audit rejected"],
            "adjusted_confidence": confidence,
        },
    )
    monkeypatch.setattr(
        "internal.council.hourly_pick.attach_council_prediction",
        lambda *a, **k: {"statement": "test", "reference_price": price},
    )
    monkeypatch.setattr(
        "internal.council.hourly_pick.unpack_score_learning_fields",
        lambda score: {
            "signal_impact": impact,
            "signal_contributions": None,
            "active_signals": [],
        },
    )
    monkeypatch.setattr("internal.council.hourly_pick.pick_reasons", lambda *a, **k: [])


def is_long(payload: Any) -> bool:
    """True when a payload presents a LONG: a long/buy action or a published pick."""
    if not isinstance(payload, dict):
        return False
    return str(payload.get("action", "")).upper() in ("LONG", "BUY") or bool(payload.get("pick"))
