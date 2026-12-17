"""#1739: cockpit picks snapshot must not serve stale day block on hour-cache hit."""

from __future__ import annotations

import time

import pytest

from internal.council.score_cache import universe_cache_key
from tests.fail_closed_testutil import (
    LIVE_SOURCE,
    SUBNETS,
    hold_row,
    install_daily_picks,
    published_row,
)


def _stable_hour_inputs():
    return ([dict(s) for s in SUBNETS], {}, LIVE_SOURCE)


@pytest.fixture
def picks_snapshot(monkeypatch):
    import internal.cockpit.picks_snapshot as ps

    monkeypatch.setattr(ps, "_hour_inputs", lambda: _stable_hour_inputs())
    monkeypatch.setattr(ps, "_load_hour_picks", lambda inputs=None: [])
    monkeypatch.setattr(
        ps,
        "_SNAPSHOT_CACHE",
        {"at": 0.0, "payload": None, "fingerprint": None},
    )
    return ps


def test_probe_c_cockpit_stale_day_long_to_hold_within_ttl(
    picks_snapshot, tmp_path, monkeypatch
):
    """LONG on disk at first build; HOLD before TTL expires → second call serves HOLD."""
    ps = picks_snapshot
    monkeypatch.setattr(ps, "_SNAPSHOT_TTL", 60)
    hour_builds: list[int] = []

    def _hour_once(inputs=None):
        hour_builds.append(1)
        return []

    monkeypatch.setattr(ps, "_load_hour_picks", _hour_once)

    install_daily_picks(tmp_path, monkeypatch, [published_row()])
    first = ps.build_picks_snapshot()
    assert str(first["day"]["action"]).upper() == "LONG"
    assert first["day"]["published"] is True

    install_daily_picks(tmp_path, monkeypatch, [hold_row()])
    second = ps.build_picks_snapshot()
    assert str(second["day"]["action"]).upper() == "HOLD"
    assert second["day"]["published"] is False
    assert second["day"]["pick"] is None
    assert hour_builds == [1]
    assert second["hour"] == first["hour"]


def test_picks_snapshot_utc_midnight_rollover_refreshes_day_block(
    picks_snapshot, tmp_path, monkeypatch
):
    """Cache hit with stable hour inputs must reflect today's UTC row, not yesterday LONG."""
    ps = picks_snapshot
    monkeypatch.setattr(ps, "_SNAPSHOT_TTL", 60)

    yesterday = "2099-01-01"
    today_str = "2099-01-02"
    rows, ctx, source = _stable_hour_inputs()
    fingerprint = (universe_cache_key(rows, ctx), source)
    stale_day = {
        "action": "LONG",
        "published": True,
        "reason": "yesterday",
        "date": yesterday,
        "timestamp_utc": f"{yesterday}T23:59:00Z",
        "pick": published_row(date=yesterday)["pick"],
        "candidate": None,
    }
    ps._SNAPSHOT_CACHE.update(
        at=time.time(),
        fingerprint=fingerprint,
        payload={
            "type": "cockpit.picks",
            "version": 1,
            "emitted_at": f"{yesterday}T23:59:30Z",
            "hour": {
                "picks": [],
                "meta": {
                    "lens": "exploratory",
                    "note": "1h watch — not today's audited 24h call",
                    "changed": False,
                    "previous_lead": None,
                    "quiet_reason": "Council quiet on 1h — no name cleared the short lens",
                },
            },
            "day": stale_day,
        },
    )

    install_daily_picks(
        tmp_path,
        monkeypatch,
        [
            published_row(date=yesterday),
            hold_row(date=today_str),
        ],
    )

    class _FixedDateTime:
        @classmethod
        def now(cls, tz=None):
            from datetime import datetime, timezone as tz_mod

            return datetime(2099, 1, 2, 0, 0, 30, tzinfo=tz_mod.utc)

        @classmethod
        def fromtimestamp(cls, *args, **kwargs):
            from datetime import datetime

            return datetime.fromtimestamp(*args, **kwargs)

    monkeypatch.setattr("internal.cockpit.picks_snapshot.datetime", _FixedDateTime)
    monkeypatch.setattr("internal.council.daily_pick_engine.datetime", _FixedDateTime)

    out = ps.build_picks_snapshot()
    assert out["day"]["date"] == today_str
    assert str(out["day"]["action"]).upper() == "HOLD"
    assert out["day"]["published"] is False
    assert out["day"]["reason"] == "held"
