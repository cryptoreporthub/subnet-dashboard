"""PR-B parity tests (issue #1743 comment 7821248753 tests 16-20f)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURE_ROOT = Path("tests/fixtures/council_ledger")


def _sample_subnet(netuid: int, **overrides) -> dict:
    base = {
        "netuid": netuid,
        "name": f"SN{netuid}",
        "symbol": f"SN{netuid}",
        "emission": 2.0,
        "apy": 40.0,
        "volume": 600_000,
        "market_cap": 15_000_000,
        "price": 10.0 + netuid * 0.1,
        "price_change_24h": 8.0 - netuid,
        "price_change_7d": 15.0,
        "price_change_30d": 30.0,
        "status": "active",
    }
    base.update(overrides)
    return base


def _fixture_dirs():
    if not FIXTURE_ROOT.is_dir():
        return []
    return sorted(p for p in FIXTURE_ROOT.iterdir() if p.is_dir())


@pytest.mark.parametrize("fixture_dir", _fixture_dirs(), ids=lambda p: p.name)
def test_parity_recorded_days(fixture_dir: Path, tmp_path, monkeypatch):
    from internal.council import pick_score_cache
    from internal.council_ledger.snapshot import resolve_scoring_snapshot
    from internal.council_ledger.scorer import (
        first_parity_mismatch,
        select_daily_decision_pure,
        score_universe_pure,
    )
    from internal.council.daily_pick import select_daily_pick

    cache_path = str(tmp_path / "parity_pick_score_cache.json")
    monkeypatch.setattr(pick_score_cache, "CACHE_PATH", cache_path)
    monkeypatch.setattr(pick_score_cache, "LOCK_PATH", cache_path + ".lock")
    pick_score_cache.clear_for_tests()

    meta = json.loads((fixture_dir / "meta.json").read_text(encoding="utf-8"))
    subnets = json.loads((fixture_dir / "subnets.json").read_text(encoding="utf-8"))
    feed_meta = meta.get("feed_meta") or {}
    feed_meta.setdefault("market_context", meta.get("market_context") or {})
    as_of = meta["as_of"]
    publish_gate = float(meta.get("publish_gate", 0.5))
    feed_source = meta.get("feed_source_raw") or "taomarketcap"

    snapshot = resolve_scoring_snapshot(subnets, feed_meta, as_of=as_of)
    pure_rows = score_universe_pure(snapshot)
    pure_decision = select_daily_decision_pure(snapshot, publish_gate=publish_gate)

    # Legacy hot path must see the same frozen scoring context as the ledger snapshot
    # (bare meta["market_context"] + pick_score_cache hits caused CI-only parity skew).
    legacy = select_daily_pick(
        subnets,
        market_context=dict(snapshot.market_context),
        feed_source=feed_source,
    )
    mismatch = first_parity_mismatch(legacy, pure_decision)
    assert mismatch is None, mismatch
    assert pure_rows


def test_pure_decision_runtime_no_env_reads(monkeypatch):
    import os

    from internal.council_ledger.scorer import select_daily_decision_pure
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    monkeypatch.setattr(
        "internal.council.scoring_context.enrich_scoring_market_context",
        lambda ctx=None: dict(ctx or {}),
    )
    empty_cache: dict = {}
    feed_meta = {
        "market_context": {
            "weights": {"quant": 0.3, "hype": 0.25, "dark_horse": 0.2, "technical": 0.25},
            "impact_strength": 1.0,
            "signal_weights": {"day": {}, "hour": {}},
            "resolver_hit_rate": None,
            "_price_cache_override": empty_cache,
            "telegram_conviction_rows": None,
            "scenario_memory_scenarios": [],
            "skip_pump_overlay": True,
        },
        "snapshot_status": "ok",
        "snapshot_degraded": False,
        "_universe_snapshot_read": True,
        "day_horizon_hours": 24,
        "publish_gate": 0.5,
        "impact_strength": 1.0,
        "red_team_max_haircut": 0.12,
        "signal_weights": {"day": {}, "hour": {}},
    }
    subnets = [_sample_subnet(1), _sample_subnet(2)]
    snap = resolve_scoring_snapshot(subnets, feed_meta, as_of="2026-12-01T00:15:00Z")

    monkeypatch.setattr(
        "internal.council.memory_scoring.disposition_score_adjustment",
        lambda *_a, **_k: 0.0,
    )
    monkeypatch.setattr(
        "internal.council.memory_scoring.scenario_outcome_adjustment",
        lambda *_a, **_k: 0.0,
    )
    env_hits: list[str] = []
    real_get = os.environ.get

    def _tracking_get(key, default=None):
        env_hits.append(str(key))
        return real_get(key, default)

    monkeypatch.setattr("os.environ.get", _tracking_get)
    result = select_daily_decision_pure(snap)
    assert result["action"] in {"long", "HOLD"}
    frozen_env = {
        "IMPACT_STRENGTH",
        "DAY_PICK_HORIZON_HOURS",
        "ACC2_DAY_HORIZON_HOURS",
        "RED_TEAM_MAX_HAIRCUT",
    }
    leaked = frozen_env.intersection(env_hits)
    assert not leaked, f"snapshot-frozen env keys read during pure decision: {sorted(leaked)}"


def test_pure_decision_ignores_impact_strength_env_after_snapshot(monkeypatch):
    from internal.council_ledger.scorer import select_daily_decision_pure
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    feed_meta = {
        "market_context": {
            "weights": {"quant": 0.3, "hype": 0.25, "dark_horse": 0.2, "technical": 0.25},
            "impact_strength": 1.0,
            "signal_weights": {"day": {}, "hour": {}},
            "resolver_hit_rate": None,
            "_price_cache_override": {},
            "telegram_conviction_rows": None,
            "scenario_memory_scenarios": [],
        },
        "snapshot_status": "ok",
        "snapshot_degraded": False,
        "_universe_snapshot_read": True,
        "day_horizon_hours": 24,
        "publish_gate": 0.5,
        "impact_strength": 1.0,
        "red_team_max_haircut": 0.12,
        "signal_weights": {"day": {}, "hour": {}},
    }
    subnets = [_sample_subnet(1), _sample_subnet(2)]
    snap = resolve_scoring_snapshot(subnets, feed_meta, as_of="2026-12-01T00:15:00Z")
    baseline = select_daily_decision_pure(snap)
    monkeypatch.setenv("IMPACT_STRENGTH", "2")
    after = select_daily_decision_pure(snap)
    assert after["score"] == baseline["score"]
    assert after["final_confidence"] == baseline["final_confidence"]


def test_scored_universe_path_matches_direct_on_tags_and_telegram(monkeypatch):
    from internal.council_ledger.scorer import (
        score_subnet_pure,
        score_universe_pure,
        select_daily_decision_pure,
    )
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    feed_meta = {
        "market_context": {
            "weights": {"quant": 0.25, "hype": 0.25, "dark_horse": 0.25, "technical": 0.25},
            "impact_strength": 1.0,
            "signal_weights": {"day": {}, "hour": {}},
            "resolver_hit_rate": None,
            "_price_cache_override": {},
            "telegram_conviction_rows": None,
            "scenario_memory_scenarios": [],
        },
        "snapshot_status": "ok",
        "snapshot_degraded": False,
        "_universe_snapshot_read": True,
        "day_horizon_hours": 24,
        "publish_gate": 0.5,
        "impact_strength": 1.0,
        "red_team_max_haircut": 0.12,
        "signal_weights": {"day": {}, "hour": {}},
    }
    subnets = [_sample_subnet(3), _sample_subnet(4)]
    snap = resolve_scoring_snapshot(subnets, feed_meta, as_of="2026-12-01T00:15:00Z")
    tags = {"regime": "breakout", "tags": ["vol_surge"]}
    tel = {"applied": True, "adjustment_points": 1.5, "withheld_reasons": []}
    real_score = score_subnet_pure

    def tagged_score(snapshot, subnet):
        out = dict(real_score(snapshot, subnet))
        out["scenario_tags"] = tags
        out["telegram_evidence_calibration"] = tel
        return out

    monkeypatch.setattr(
        "internal.council_ledger.scorer.score_subnet_pure", tagged_score
    )
    direct = select_daily_decision_pure(snap)
    via_rows = select_daily_decision_pure(
        snap, scored_universe=score_universe_pure(snap)
    )
    assert direct.get("scenario_tags") == tags
    assert via_rows.get("scenario_tags") == tags
    assert via_rows.get("scenario_tags") == direct.get("scenario_tags")
    assert direct.get("telegram_evidence_calibration") == tel
    assert via_rows.get("telegram_evidence_calibration") == tel


def test_prewarm_not_called_inside_selection(monkeypatch):
    from internal.council import daily_pick

    calls = []

    def _prewarm():
        calls.append(True)
        return True

    monkeypatch.setattr(
        "internal.indicators.tmc_singleflight.prewarm",
        _prewarm,
        raising=False,
    )
    daily_pick.select_daily_pick([], feed_source="taomarketcap")
    assert calls == []


def test_impact_strength_explicit(monkeypatch):
    from internal.council_ledger.scorer import score_subnet_pure
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    sn = _sample_subnet(7)
    feed_meta = {
        "impact_strength": 1.0,
        "market_context": {
            "weights": {"quant": 0.3, "hype": 0.25, "dark_horse": 0.2, "technical": 0.25},
            "impact_strength": 1.0,
            "signal_weights": {"day": {}, "hour": {}},
            "_price_cache_override": {},
            "resolver_hit_rate": None,
            "telegram_conviction_rows": None,
            "scenario_memory_scenarios": [],
            "skip_pump_overlay": True,
        },
        "_universe_snapshot_read": True,
        "snapshot_status": "ok",
        "signal_weights": {"day": {}, "hour": {}},
    }
    load_calls: list[int] = []

    def _track_load(*_a, **_k):
        load_calls.append(1)
        return 1.0

    monkeypatch.setattr("internal.council.weights.load_impact_strength", _track_load)
    snap = resolve_scoring_snapshot([sn], feed_meta, as_of="2026-12-02T00:15:00Z")
    load_calls.clear()
    score_subnet_pure(snap, sn)
    assert load_calls == [], "score_subnet_pure must not call load_impact_strength"


def test_snapshot_single_feed_read(monkeypatch):
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    calls = {"n": 0}

    def _read():
        calls["n"] += 1
        return [], False

    monkeypatch.setattr("internal.subnets.feed._read_snapshot_rows", _read)
    resolve_scoring_snapshot([_sample_subnet(1)], {}, as_of="2026-12-03T00:15:00Z")
    assert calls["n"] == 1
    resolve_scoring_snapshot(
        [_sample_subnet(1)],
        {"snapshot_status": "ok", "_universe_snapshot_read": True},
        as_of="2026-12-03T00:15:00Z",
    )
    assert calls["n"] == 1


def test_blockers_pure_gate_argument():
    from internal.council_ledger.scorer import evaluate_publish_blockers_pure

    candidate = {
        "final_confidence": 0.45,
        "subnet": _sample_subnet(3),
        "signal_impact": {"net_direction": "bullish", "net_predicted_pct": 1.0},
        "prediction": {"reference_price": 10.0},
    }
    audit = {"approved": True}
    blocked_lo = evaluate_publish_blockers_pure(
        candidate, audit, feed_source_raw="live", price=1.0, publish_gate=0.6
    )
    clear_hi = evaluate_publish_blockers_pure(
        candidate, audit, feed_source_raw="live", price=1.0, publish_gate=0.4
    )
    assert "confidence_below_gate" in blocked_lo
    assert "confidence_below_gate" not in clear_hi


def test_staged_total_matches_legacy_score():
    from internal.council_ledger.scorer import score_subnet_pure
    from internal.council_ledger.snapshot import resolve_scoring_snapshot
    from internal.council.state_vector import score_subnet_for_day

    subnets = [_sample_subnet(1), _sample_subnet(2)]
    meta = {
        "as_of": "2026-12-04T00:15:00Z",
        "market_context": {"tao_change_24h": -1.0},
        "feed_meta": {"snapshot_status": "ok", "_universe_snapshot_read": True},
    }
    snap = resolve_scoring_snapshot(subnets, meta["feed_meta"], as_of=meta["as_of"])
    for sn in subnets:
        pure = score_subnet_pure(snap, sn)
        legacy = score_subnet_for_day(sn, snap.market_context)
        assert pure["total_score"] == legacy["total_score"]


def test_build_stores_applied_weights_not_raw():
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    meta = {
        "market_context": {"tao_change_24h": -4.0, "breadth": "weak"},
        "snapshot_status": "ok",
        "_universe_snapshot_read": True,
    }
    snap = resolve_scoring_snapshot([_sample_subnet(1)], meta, as_of="2026-12-05T00:15:00Z")
    assert snap.weights_applied != snap.weights_raw


def test_net_direction_and_impacts_every_row():
    from internal.council_ledger.scorer import score_universe_pure
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    subnets = [_sample_subnet(1), _sample_subnet(2), _sample_subnet(3)]
    meta = {"snapshot_status": "ok", "_universe_snapshot_read": True}
    snap = resolve_scoring_snapshot(subnets, meta, as_of="2026-12-06T00:15:00Z")
    rows = score_universe_pure(snap)
    assert len(rows) == 3
    for row in rows:
        assert row.get("net_direction")
        assert isinstance(row.get("signal_impact"), dict)


def test_confidence_components_reproduce_confidence():
    from internal.council.state_vector import _compute_technical_indicators
    from internal.council_ledger.scorer import compute_confidence_components_pure
    from internal.council_ledger.scorer import score_subnet_pure
    from internal.council_ledger.snapshot import resolve_scoring_snapshot

    sn = _sample_subnet(9)
    snap = resolve_scoring_snapshot(
        [sn],
        {"snapshot_status": "ok", "_universe_snapshot_read": True},
        as_of="2026-12-07T00:15:00Z",
    )
    score = score_subnet_pure(snap, sn)
    indicators = _compute_technical_indicators(sn, allow_hydration=False)
    experts = {
        k: float(v)
        for k, v in (score.get("expert_contributions") or {}).items()
        if k in {"quant", "hype", "dark_horse", "technical"}
    }
    parts = compute_confidence_components_pure(
        sn,
        indicators,
        experts,
        total_score=score.get("total_score"),
        resolver_hit_rate=snap.resolver_hit_rate,
    )
    assert parts["confidence"] == score["confidence"]


@pytest.fixture
def fixture_dir_optional():
    dirs = _fixture_dirs()
    if not dirs:
        pytest.skip("no parity fixtures")
    return dirs[0]