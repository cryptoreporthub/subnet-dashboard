"""LEARNING_FREEZE (#1725): with the flag on, no code path moves a council, signal, impact or judge weight.

Each freeze test runs the real writer against a tmp soul_map holding known non-default weights. The
`off` control runs first and proves the same call writes. The `on` run then asserts the soul_map bytes
are unchanged, no weight-change trail was emitted, and the `learning_frozen skip writer=...` line is
logged. `internal.learning.freeze` is imported inside the one test that needs it, so a missing module
fails that test alone and every other test fails on behaviour.
"""

from __future__ import annotations

import ast
import hashlib
import itertools
import json
import logging
import re
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from internal.learning import trail_bus
from tests.test_boot_rebalance_gated_on_unpublished_epoch import (  # noqa: F401  (ledger is a fixture)
    EPOCH_2_NAME,
    REQ_2,
    _web_boot,
    _worker_boot,
    ledger,
)
from tests.test_phase_n_calibration import _resolved_row, _write_predictions

REPO = Path(__file__).resolve().parent.parent
FREEZE = "LEARNING_FREEZE"
SKIP_PREFIX = "learning_frozen skip"
SAVE_WEIGHTS = "save_weights|_save_weights_outcome"

EXPERTS = {"quant": 1.3, "hype": 0.7, "dark_horse": 1.1, "technical": 0.9}
NEAR_FLAT = {"quant": 1.04, "hype": 0.97, "dark_horse": 1.02, "technical": 0.98}
REPLACEMENT = {"quant": 1.9, "hype": 0.2, "dark_horse": 1.5, "technical": 0.5}
DAY_SIGNAL, HOUR_SIGNAL = "macd_cross", "mfi_flow"
JUDGES = {"oracle": 0.4, "echo": 0.25, "pulse": 0.35}
IMPACT = 1.4
STAMP = "2026-12-01T00:00:00+00:00"


def soul_blob(experts=EXPERTS):
    return {
        "adversarial_state": {
            "council_weights": dict(experts),
            "signal_weights": {"day": {DAY_SIGNAL: 0.8, "rsi_crossover": 1.2}, "hour": {HOUR_SIGNAL: 0.9}},
            "impact_strength": IMPACT,
            "last_weight_update": STAMP,
        },
        "expert_weights": dict(experts),
        "judge_weights": dict(JUDGES),
    }


class Soul:
    """The tmp soul_map.json every test reads and writes."""

    def __init__(self, path: Path, base: dict):
        self.path = path
        self.reset(base)

    def reset(self, base=None):
        from internal.store import soul_map_io

        if base is not None:
            self.base = base
        self.path.write_text(json.dumps(self.base, indent=2, sort_keys=True))
        soul_map_io._cache.clear()

    def digest(self) -> str:
        """Hash of everything but soul_map_state, plus soul_map_state.expert_weights (a legacy weight slot).
        The freeze blocks weights, not the file (spec section 4): the learning trail, resolved-id ledger,
        pick mirrors and rotation tokens all live under soul_map_state and keep writing."""
        blob = self.blob()
        digest = {k: v for k, v in blob.items() if k != "soul_map_state"}
        digest["soul_map_state.expert_weights"] = (blob.get("soul_map_state") or {}).get("expert_weights")
        return hashlib.sha256(json.dumps(digest, sort_keys=True).encode()).hexdigest()

    def blob(self) -> dict:
        return json.loads(self.path.read_text())


@pytest.fixture
def soul(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("IMPACT_STRENGTH", raising=False)
    monkeypatch.delenv("GRADING_MODE", raising=False)
    (tmp_path / "data").mkdir(exist_ok=True)
    return Soul(tmp_path / "data" / "soul_map.json", soul_blob())


@pytest.fixture
def emits(monkeypatch):
    calls: list[str] = []

    def spy(name):
        def fn(*_a, **_kw):
            calls.append(name)
            return SimpleNamespace(kind="committed")

        return fn

    monkeypatch.setattr(trail_bus, "emit_weight_change", spy("emit_weight_change"))
    monkeypatch.setattr(trail_bus, "emit_impact_strength_change", spy("emit_impact_strength_change"))
    return calls


class Freeze:
    """Runs one call with the flag off (it must write), then on (it must not)."""

    def __init__(self, soul, emits, caplog, monkeypatch):
        self.soul, self.emits, self.caplog, self.mp = soul, emits, caplog, monkeypatch
        caplog.set_level(logging.INFO)

    def _start(self, value):
        self.mp.setenv(FREEZE, value)
        self.caplog.clear()
        self.emits.clear()
        return self.soul.digest()

    def skip_lines(self):
        return [m for m in (r.getMessage() for r in self.caplog.records) if m.startswith(SKIP_PREFIX)]

    def off(self, call, *, writes=True, expect_emit=False):
        before = self._start("off")
        result = call()
        if writes:
            assert self.soul.digest() != before, "control: with LEARNING_FREEZE=off this call must write"
        if expect_emit:
            assert self.emits, "control: with LEARNING_FREEZE=off this call must emit a weight change"
        assert not self.skip_lines(), "control: nothing may be skipped when the flag is off"
        self.soul.reset()
        return result

    def on(self, call, writers=()):
        before = self._start("on")
        result = call()
        assert self.soul.digest() == before, "LEARNING_FREEZE=on: a soul_map key outside soul_map_state changed"
        assert self.emits == [], f"LEARNING_FREEZE=on: weight-change trail emitted {self.emits}"
        lines = self.skip_lines()
        for writer in [writers] if isinstance(writers, str) else writers:
            assert any(re.match(rf"{SKIP_PREFIX} writer=(?:{writer})\b", m) for m in lines), (
                f"no '{SKIP_PREFIX} writer={writer}' line in {lines}"
            )
        return result


@pytest.fixture
def freeze(soul, emits, caplog, monkeypatch):
    return Freeze(soul, emits, caplog, monkeypatch)


@pytest.fixture
def client(monkeypatch):
    import server
    from internal.rate_limit import get_limiter

    monkeypatch.delenv("WRITE_API_TOKEN", raising=False)
    monkeypatch.setenv("RUN_MODE", "worker")
    limiter = get_limiter()
    if limiter is not None:
        limiter.reset()
    yield TestClient(server.app)
    if limiter is not None:
        limiter.reset()


@pytest.fixture
def published(ledger, soul):
    """Both epoch archives published, near-flat saved weights, so a boot or manual rebalance would save."""
    (ledger / f".staging-{REQ_2}.json").rename(ledger / EPOCH_2_NAME)
    soul.reset(soul_blob(NEAR_FLAT))
    return soul


# ---------------------------------------------------------------- 1. the flag


def test_flag_fails_closed(monkeypatch):
    from internal.learning.freeze import learning_frozen

    monkeypatch.delenv(FREEZE, raising=False)
    assert learning_frozen() is True, "unset must freeze"
    for value in ("", "  ", "garbage", "on", "ON", "1", "true", "yes", "maybe"):
        monkeypatch.setenv(FREEZE, value)
        assert learning_frozen() is True, f"{value!r} must freeze"
    for value in ("off", "OFF", "0", "false", "False", "no", "No", " off "):
        monkeypatch.setenv(FREEZE, value)
        assert learning_frozen() is False, f"{value!r} must not freeze"


# ---------------------------------------------------------------- 2. primitives P1-P4


def test_nudge_expert_frozen(freeze, soul):
    from internal.council.weights import nudge_expert

    call = lambda: nudge_expert("quant", True, str(soul.path))  # noqa: E731
    assert freeze.off(call) == pytest.approx(1.32)
    assert freeze.on(call, "nudge_expert") is None


def test_nudge_signal_weight_frozen_day_and_hour(freeze, soul):
    from internal.council.weights import nudge_signal_weight

    for horizon, signal, expected in (("day", DAY_SIGNAL, 0.82), ("hour", HOUR_SIGNAL, 0.92)):
        call = lambda: nudge_signal_weight(horizon, signal, True, str(soul.path))  # noqa: E731
        assert freeze.off(call, expect_emit=True) == pytest.approx(expected)
        assert freeze.on(call, "nudge_signal_weight") is None


def test_nudge_impact_strength_frozen(freeze, soul):
    from internal.council.weights import load_impact_strength, nudge_impact_strength

    call = lambda: nudge_impact_strength(True, tier="small", path=str(soul.path))  # noqa: E731
    assert freeze.off(call) == pytest.approx(1.42)
    assert freeze.on(call, "nudge_impact_strength") == pytest.approx(IMPACT)
    assert load_impact_strength(str(soul.path)) == pytest.approx(IMPACT)


def test_nudge_judge_frozen(freeze, soul):
    from internal.judges.weights import nudge_judge

    call = lambda: nudge_judge("oracle", True, str(soul.path))  # noqa: E731
    assert freeze.off(call, expect_emit=True) == pytest.approx(0.42)
    assert freeze.on(call, "nudge_judge") is None


# ---------------------------------------------------------------- 3. bulk savers P5-P8


def _saver(name, *args, **kwargs):
    def call(path):
        from internal.council import weights as council
        from internal.judges import weights as judges

        fn = getattr(council, name, None) or getattr(judges, name)
        return fn(*args, str(path), **kwargs)

    return call


SIGNALS_REPLACEMENT = {"day": {DAY_SIGNAL: 1.9}, "hour": {HOUR_SIGNAL: 0.2}}
BULK = [
    ("save_weights", _saver("save_weights", REPLACEMENT), SAVE_WEIGHTS, True, False),
    (
        "save_weights_outcome",
        _saver("save_weights", REPLACEMENT, return_outcome=True),
        SAVE_WEIGHTS,
        (True, True),
        (False, False),
    ),
    ("save_signal_weights", _saver("save_signal_weights", SIGNALS_REPLACEMENT), "save_signal_weights", None, None),
    ("save_impact_strength", _saver("save_impact_strength", 1.9), "save_impact_strength", 1.9, IMPACT),
    ("save_judge_weights", _saver("save_judge_weights", {"oracle": 0.1, "echo": 0.5, "pulse": 0.4}), "save_judge_weights", True, False),
]


@pytest.mark.parametrize("name,call,writer,off_result,on_result", BULK, ids=[b[0] for b in BULK])
def test_bulk_savers_frozen(freeze, soul, name, call, writer, off_result, on_result):
    bound = lambda: call(soul.path)  # noqa: E731
    assert freeze.off(bound) == off_result
    assert freeze.on(bound, writer) == on_result


# ---------------------------------------------------------------- 4. resolver W1-W4


class _ClosingJudge:
    def __init__(self, name):
        self.name = name

    def close_position(self, _prediction, actual_pct, outcome):
        return {"pnl_pct": 1.0}

    def record_postmortem(self, *_a, **_kw):
        return None


@pytest.fixture
def resolver_world(soul, monkeypatch):
    from internal.council import pick_history, prediction_trace, resolver, scenario_memory, signal_expert
    from internal.judges import tracker
    from internal.learning import evidence, trail_events

    (soul.path.parent / "judge_portfolios.json").write_text(
        json.dumps({n: {"open_positions": [], "closed_positions": []} for n in JUDGES})
    )
    monkeypatch.setattr(tracker, "all_judges", lambda: [_ClosingJudge(n) for n in JUDGES])
    monkeypatch.setattr(resolver, "fetch_prices", lambda _subnets=None: {})
    monkeypatch.setattr(resolver, "hydrate_candles_for_netuid", lambda *_a, **_kw: False)
    monkeypatch.setattr(
        resolver, "lookup_horizon_price", lambda *_a, **_kw: ("ok", 12.0, {"price_source": "test", "price_lag_seconds": 0})
    )
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    monkeypatch.setattr(evidence, "evidence_population", lambda _row: "council_published")
    monkeypatch.setattr(signal_expert, "expert_for_replay_row", lambda _row: "quant")
    for module, name in (
        (prediction_trace, "record_prediction_resolved"),
        (trail_events, "emit_prediction_resolved"),
        (pick_history, "finalize_from_prediction"),
        (scenario_memory, "record_outcome"),
    ):
        monkeypatch.setattr(module, name, lambda *_a, **_kw: None)

    receipts: list[bool] = []
    real_receipt = tracker._write_judge_nudge_receipt

    def spy_receipt(row_key, judge_name, prediction, *, nudged=True):
        receipts.append(nudged)
        return real_receipt(row_key, judge_name, prediction, nudged=nudged)

    monkeypatch.setattr(tracker, "_write_judge_nudge_receipt", spy_receipt)
    run_ids = itertools.count()

    def due_row(run, horizon):
        now = datetime.now(timezone.utc)
        hours = 24 if horizon == "day" else 1
        signal = DAY_SIGNAL if horizon == "day" else HOUR_SIGNAL
        iso = lambda dt: dt.isoformat().replace("+00:00", "Z")  # noqa: E731
        return {
            "id": f"{horizon}-{run}",
            "netuid": 7,
            "name": "Test",
            "status": "pending",
            "horizon_type": horizon,
            "horizon_hours": hours,
            "direction": "up",
            "expert": "quant",
            "pick_source": "council",
            "reference_price": 10.0,
            "predicted_pct": 5.0 if horizon == "day" else 4.0,
            "market_impact": {"tier": "small"},
            "signal_contributions": {signal: {"score": 0.9}},
            "active_signals": [signal],
            "predicted_at": iso(now - timedelta(hours=hours, minutes=2)),
            "resolve_at": iso(now - timedelta(seconds=60)),
        }

    def drive(path_kind):
        """Grade one fresh day row and one fresh hour row. Fresh ids, so no receipt from an earlier run applies."""
        from internal.store import soul_map_io

        run = next(run_ids)
        rows = [due_row(run, "day"), due_row(run, "hour")]
        if path_kind == "immediate":
            graded = [resolver.resolve_prediction(row, current_price=12.0) for row in rows]
        else:
            ledger_path = soul.path.parent / "predictions.json"
            ledger_path.write_text(json.dumps({"predictions": rows, "resolved": [], "stats": {}}))
            soul_map_io._cache.clear()
            resolver._resolve_due_predictions(subnets=[])
            wanted = {row["id"] for row in rows}
            graded = [r for r in json.loads(ledger_path.read_text())["resolved"] if r.get("id") in wanted]
        assert len(graded) == 2 and all(r.get("status") == "resolved" for r in graded), (
            f"both rows must grade through the {path_kind} path: {[(r.get('id'), r.get('status')) for r in graded]}"
        )
        return graded

    return SimpleNamespace(drive=drive, receipts=receipts)


@pytest.mark.parametrize("path_kind", ["deferred", "immediate"])
def test_resolver_end_to_end_frozen(freeze, soul, resolver_world, path_kind):
    from internal.learning import expired_recovery
    from internal.learning.predictions_store import _row_key

    call = lambda: resolver_world.drive(path_kind)  # noqa: E731
    graded = freeze.off(call, expect_emit=True)
    assert all(r["correct"] is True and r.get("impact_strength_after") is not None for r in graded)
    assert resolver_world.receipts and all(resolver_world.receipts), "control: judges nudge, so receipts are nudged=True"

    resolver_world.receipts.clear()
    writers = ("nudge_expert", "nudge_signal_weight", "nudge_impact_strength", "nudge_judge")
    graded = freeze.on(call, writers)

    assert all(r["correct"] is True for r in graded), "grading itself must still run"
    for row in graded:
        assert row.get("impact_strength_after") is None, "a frozen impact nudge must not stamp the row"
        assert not (row.get("learning_effects") or {}).get("pending"), "no learning effect may stay pending"
        for judge in JUDGES:
            assert expired_recovery.has_effect_receipt(_row_key(row), f"judge_nudge:{judge}"), (
                f"terminal receipt missing for {judge} on {row['id']}"
            )
    assert resolver_world.receipts and not any(resolver_world.receipts), (
        "a frozen judge nudge writes its receipt with nudged=False"
    )


# ---------------------------------------------------------------- 5. boot and rebalance W5-W8


@pytest.mark.parametrize("boot", [_web_boot, _worker_boot], ids=["web", "worker"])
def test_boot_rebalance_frozen_web_and_worker(freeze, published, monkeypatch, boot):
    from internal.council import weights

    monkeypatch.setenv("COUNCIL_WEIGHT_REBALANCE_ON_BOOT", "on")
    replays: list[int] = []
    real_replay = weights.replay_weights_from_predictions

    def spy_replay(*args, **kwargs):
        replays.append(1)
        return real_replay(*args, **kwargs)

    monkeypatch.setattr(weights, "replay_weights_from_predictions", spy_replay)
    call = lambda: boot(monkeypatch)  # noqa: E731
    freeze.off(call)
    assert replays, "control: the boot rebalance replays the ledger"
    replays.clear()
    freeze.on(call)
    assert replays == [], "a frozen boot must not even replay the ledger"


def test_rebalance_route_frozen(freeze, published, client):
    url = "/api/learning/rebalance-weights"
    assert freeze.off(lambda: client.post(url)).status_code == 200

    resp = freeze.on(lambda: client.post(url))
    assert resp.status_code == 409
    assert "learning_frozen" in resp.text

    dry = freeze.on(lambda: client.post(url, params={"dry_run": "true"}))
    assert dry.status_code == 200
    assert set(dry.json()["data"]["after"]) >= set(EXPERTS)


def test_rebalance_council_weights_frozen(freeze, published, monkeypatch):
    from internal.council import weights as weights_mod
    from internal.council.weights import rebalance_council_weights

    writes: list[int] = []
    real_save = weights_mod.save_weights

    def spy_save(*args, **kwargs):
        writes.append(1)
        return real_save(*args, **kwargs)

    monkeypatch.setattr(weights_mod, "save_weights", spy_save)

    path = str(published.path)
    call = lambda: rebalance_council_weights(soul_map_path=path, save=True)  # noqa: E731
    assert freeze.off(call)["saved"] is True
    assert writes, "control: an unfrozen rebalance reaches the weight writer"
    writes.clear()

    result = freeze.on(call, "rebalance_council_weights")
    assert writes == [], "a frozen rebalance must not reach the weight writer"
    assert result["ok"] is False
    assert result["saved"] is False
    assert result["skipped"] == "learning_frozen"

    dry = freeze.on(lambda: rebalance_council_weights(soul_map_path=path, save=False))
    assert dry["saved"] is False and "skipped" not in dry


# ---------------------------------------------------------------- 6. calibration W9


@pytest.fixture
def calibration_world(soul, client, monkeypatch):
    monkeypatch.setenv("CALIBRATION_ADMIN_TOKEN", "freeze-admin")
    _write_predictions(soul.path.parent / "predictions.json", [_resolved_row("quant", True, idx=i) for i in range(35)])
    return {"X-Calibration-Token": "freeze-admin"}


def _join_retrain_threads():
    import threading

    for t in threading.enumerate():
        if t.name == "calibration-retrain":
            t.join(timeout=10)


def test_retrain_route_frozen(freeze, soul, client, calibration_world):
    url, headers = "/api/calibration/retrain", calibration_world

    def post(**body):
        return client.post(url, json=body, headers=headers)

    try:
        fired = freeze.off(lambda: post(force=True, **{"async": False}))
        assert fired.status_code == 200 and fired.json()["status"] == "fired"
        for async_mode in (True, False):
            resp = freeze.on(lambda: post(force=True, **{"async": async_mode}))
            assert resp.status_code == 409, f"async={async_mode}: {resp.status_code} {resp.text}"
            assert "learning_frozen" in resp.text
        dry = freeze.on(lambda: post(dry_run=True, **{"async": False}))
        assert dry.status_code == 200
        assert isinstance(dry.json()["proposed_weights"], dict)
    finally:
        _join_retrain_threads()


def test_calibration_fire_frozen(freeze, soul):
    from internal.calibration import pipeline

    path = str(soul.path)
    run = lambda **kw: pipeline.run_calibration_pipeline(  # noqa: E731
        soul_map_path=path, predictions_path=str(soul.path.parent / "predictions.json"), **kw
    )
    _write_predictions(soul.path.parent / "predictions.json", [_resolved_row("quant", True, idx=i) for i in range(35)])

    assert freeze.off(lambda: run(force=True))["status"] == "fired"
    result = freeze.on(lambda: run(force=True))
    assert result["status"] == "learning_frozen"
    assert "formula_version" not in result
    assert freeze.on(lambda: run(dry_run=True))["status"] == "dry_run"

    proposed = dict(REPLACEMENT)
    assert freeze.off(lambda: pipeline.fire_weights(proposed, soul_map_path=path), expect_emit=False)["quant"] == pytest.approx(1.9)

    def fire():
        with pytest.raises(pipeline.FireError, match="save_refused"):
            pipeline.fire_weights(proposed, soul_map_path=path)

    freeze.on(fire)


# ---------------------------------------------------------------- 7. reads, feedback, dormant writers


def test_load_weights_legacy_map_frozen(freeze, soul):
    from internal.council.weights import load_weights

    legacy = {"adversarial_state": {"council_weights": {"quant": 0.41, "hype": 0.1, "contrarian": 1.08, "technical": 0.12}}}
    soul.reset(legacy)
    (soul.path.parent / "predictions.json").write_text(json.dumps({"predictions": [], "resolved": []}))
    call = lambda: load_weights(str(soul.path))  # noqa: E731

    repaired = freeze.off(call)
    assert "contrarian" not in repaired
    loaded = freeze.on(call)
    assert loaded == {"quant": 0.41, "hype": 0.1, "dark_horse": 1.08, "technical": 0.12}
    assert "contrarian" in soul.path.read_text(), "the frozen read must leave the legacy key in the file"


def test_mindmap_feedback_and_api_feedback_frozen(freeze, soul, client):
    body = {"subnet_id": 1, "recommendation": "quant", "actual_performance": {"correct_prediction": True}}
    mindmap = lambda: client.post("/api/mindmap/feedback", json=body)  # noqa: E731
    direct = lambda: client.post("/api/feedback", json=body)  # noqa: E731

    assert freeze.off(mindmap, expect_emit=True).json()["learning"]["expert"] == "quant"
    assert freeze.off(direct, expect_emit=True).json()["expert"] == "quant"

    assert freeze.on(mindmap).json()["learning"]["frozen"] is True
    assert freeze.on(direct).json()["frozen"] is True


def test_dormant_writers_frozen(freeze, soul):
    from internal.council import resolver
    from message_intel.self_learning import SelfLearning

    class _Db:
        def list_patterns(self, limit=20):
            return [{"success_rate": 0.8, "pattern_description": "substance in a specific subnet"}]

    audit = lambda: resolver._nudge_weights_from_judge_audit(  # noqa: E731
        {"judge_scores_at_creation": {"oracle": {"score": 0.9}}}, True
    )
    jury = lambda: SelfLearning(db=_Db()).adjust_jury_weights()  # noqa: E731
    for call in (audit, jury):
        freeze.off(call, expect_emit=call is audit)
        freeze.on(call, "nudge_expert")


def test_rebalance_script_frozen(freeze, soul, monkeypatch, capsys):
    from scripts import rebalance_expert_weights as script

    (soul.path.parent / "predictions.json").write_text(json.dumps({"predictions": [], "resolved": []}))

    def run(flag):
        monkeypatch.setattr(sys, "argv", ["rebalance_expert_weights.py", flag])
        try:
            code = script.main()
        except SystemExit as exc:
            code = exc.code
        return code, capsys.readouterr().err

    assert freeze.off(lambda: run("--save"), expect_emit=True)[0] == 0
    code, err = freeze.on(lambda: run("--save"))
    assert code == 2
    assert "learning frozen" in err
    assert freeze.on(lambda: run("--dry-run"))[0] == 0


# ---------------------------------------------------------------- 8. what stays live


def test_non_weight_writes_still_work_when_frozen(soul, monkeypatch):
    from internal.calibration.pipeline import _save_calibration_state
    from internal.council.rotation_tokens import _mirror_rotation_snapshot_to_soul_map
    from internal.learning.prediction_loop import _mirror_pick_to_soul_map

    monkeypatch.setenv(FREEZE, "on")
    _mirror_pick_to_soul_map({"netuid": 7}, {"id": "p1", "created_at": STAMP}, "day")
    _mirror_rotation_snapshot_to_soul_map([{"symbol": "SN7"}])
    assert _save_calibration_state({"last_retrain_at": STAMP}, soul_map_path=str(soul.path)) is True

    blob = soul.blob()
    assert blob["soul_map_state"]["last_day_pick"]["prediction_id"] == "p1"
    assert blob["soul_map_state"]["rotation_tokens_snapshot"]["tokens"] == [{"symbol": "SN7"}]
    assert blob["adversarial_state"]["calibration"]["last_retrain_at"] == STAMP
    base = soul_blob()
    for key in ("expert_weights", "judge_weights"):
        assert blob[key] == base[key]
    for key in ("council_weights", "signal_weights", "impact_strength", "last_weight_update"):
        assert blob["adversarial_state"][key] == base["adversarial_state"][key]


def test_stats_reports_frozen(monkeypatch):
    import server
    from internal.learning import routes

    client = TestClient(server.app)
    snap = {"engine_stats": {}, "trust_banner": {}, "watchdog": {}}
    monkeypatch.setattr(routes, "_learning_snapshot", lambda: snap)
    monkeypatch.setitem(routes._learning_snapshot_cache, "data", None)
    monkeypatch.setitem(routes._learning_snapshot_cache, "at", 0.0)

    def stats():
        resp = client.get("/api/learning/stats")
        assert resp.status_code == 200
        return resp.json()

    monkeypatch.setenv(FREEZE, "on")
    body = stats()
    assert body["status"] == "success"
    assert body["data"].get("learning_frozen") is True
    monkeypatch.setenv(FREEZE, "off")
    assert stats()["data"].get("learning_frozen") is False

    monkeypatch.setenv(FREEZE, "on")
    for failure, source in ((TimeoutError(), "timeout"), (ValueError("malformed"), "error")):

        async def boom(*_a, _failure=failure, **_kw):
            raise _failure

        monkeypatch.setattr(routes, "_to_thread_timeout", boom)
        body = stats()
        assert body["status"] == "degraded" and body["meta"]["source"] == source
        assert body["data"].get("learning_frozen") is True, f"degraded {source} response hides the freeze"


def test_learned_regime_adjustment_frozen(monkeypatch):
    from internal.council import weights

    reads: list[int] = []

    def hits():
        reads.append(1)
        return {"chop": {"quant": [True] * 12, "hype": [False] * 12}}

    monkeypatch.setattr(weights, "_expert_hits_by_regime", hits)
    static = weights.REGIME_ADJUSTMENTS["chop"]

    monkeypatch.setenv(FREEZE, "off")
    assert weights.learned_regime_adjustment("chop") != static, "control: the learned blend differs from the static table"
    assert reads

    reads.clear()
    monkeypatch.setenv(FREEZE, "on")
    assert weights.learned_regime_adjustment("chop") == static
    assert reads == [], "a frozen read must not look at predictions.json"


def test_fly_toml_freezes_learning():
    for name in ("fly.toml", "fly.worker-v2.toml"):
        env = tomllib.loads((REPO / name).read_text())["env"]
        assert env.get(FREEZE) == "on", f'{name} [env] needs {FREEZE} = "on"'


# ---------------------------------------------------------------- 9. the structural guard

WEIGHT_KEYS = frozenset({"council_weights", "expert_weights", "signal_weights", "impact_strength", "judge_weights"})
SOUL_MAP_MARKERS = frozenset({"soul_map_io", "_mutate_raw", "_write_mutate"})
SCAN_ROOTS = ("internal", "datastore", "message_intel", "scripts")
WEIGHTS_PY, JUDGE_WEIGHTS_PY = "internal/council/weights.py", "internal/judges/weights.py"
GUARDED = {
    (WEIGHTS_PY, "nudge_expert"),
    (WEIGHTS_PY, "nudge_signal_weight"),
    (WEIGHTS_PY, "nudge_impact_strength"),
    (JUDGE_WEIGHTS_PY, "nudge_judge"),
    (WEIGHTS_PY, "_save_weights_outcome"),
    (WEIGHTS_PY, "save_signal_weights"),
    (WEIGHTS_PY, "save_impact_strength"),
    (JUDGE_WEIGHTS_PY, "save_judge_weights"),
}
# Same key names, different data: formula-version metadata, and a stamp on a prediction row.
NOT_SOUL_MAP_WEIGHTS = {
    ("internal/council/formula_versions.py", "_apply_calibration_version"),
    ("internal/council/formula_versions.py", "_versions_from_blob"),
    ("internal/learning/prediction_loop.py", "record_pick"),
}
SOUL_MAP_IO = "internal/store/soul_map_io.py"


def _const_str(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _names_weight_key(node) -> bool:
    for n in ast.walk(node):
        if isinstance(n, ast.Subscript) and _const_str(n.slice) in WEIGHT_KEYS:
            return True
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("get", "setdefault"):
            if n.args and _const_str(n.args[0]) in WEIGHT_KEYS:
                return True
    return False


def _is_weight_write(node) -> bool:
    if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return any(isinstance(n, ast.Subscript) and _const_str(n.slice) in WEIGHT_KEYS for t in targets for n in ast.walk(t))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == "setdefault":
            return bool(node.args) and _const_str(node.args[0]) in WEIGHT_KEYS
        if node.func.attr == "update":
            literal = any(isinstance(a, ast.Dict) and any(_const_str(k) in WEIGHT_KEYS for k in a.keys) for a in node.args)
            kwarg = any(k.arg in WEIGHT_KEYS for k in node.keywords)
            return literal or kwarg or _names_weight_key(node.func.value)
    return False


def _writes_file(call) -> bool:
    """safe_write_json always writes. open() writes only with a mode holding w, a, x or +."""
    if getattr(call.func, "id", getattr(call.func, "attr", None)) == "safe_write_json":
        return True
    if getattr(call.func, "id", None) != "open":
        return False
    mode = call.args[1] if len(call.args) > 1 else next((k.value for k in call.keywords if k.arg == "mode"), None)
    return mode is not None and (_const_str(mode) is None or bool(set(_const_str(mode)) & set("wax+")))


def _is_direct_soul_map_io(node) -> bool:
    if not (isinstance(node, ast.Call) and _writes_file(node)):
        return False
    for n in ast.walk(node):
        if "soul_map.json" in (_const_str(n) or "") or getattr(n, "id", getattr(n, "attr", None)) == "SOUL_MAP_PATH":
            return True
    return False


class _Scan(ast.NodeVisitor):
    def __init__(self):
        self.stack: list[str] = []
        self.writes: list[tuple[int, str]] = []
        self.direct: list[int] = []

    def _function(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _function

    def generic_visit(self, node):
        if _is_weight_write(node):
            self.writes.append((node.lineno, self.stack[0] if self.stack else "<module>"))
        if _is_direct_soul_map_io(node):
            self.direct.append(node.lineno)
        super().generic_visit(node)


def _touches_soul_map(tree) -> bool:
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and (
            (n.module or "").split(".")[-1] in SOUL_MAP_MARKERS or any(a.name in SOUL_MAP_MARKERS for a in n.names)
        ):
            return True
        if isinstance(n, ast.Import) and any(a.name.split(".")[-1] in SOUL_MAP_MARKERS for a in n.names):
            return True
        if isinstance(n, ast.FunctionDef) and n.name in SOUL_MAP_MARKERS:
            return True
    return False


def scan_weight_writers(root: Path = REPO):
    """Return (writer functions found as (path, name), offenders as 'path:line message')."""
    files = [root / "server.py"] + [p for d in SCAN_ROOTS for p in sorted((root / d).rglob("*.py"))]
    found, offenders = set(), []
    for path in files:
        rel = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(), filename=rel)
        scan = _Scan()
        scan.visit(tree)
        if rel != SOUL_MAP_IO:
            offenders += [f"{rel}:{line} opens soul_map.json directly" for line in scan.direct]
        if not _touches_soul_map(tree):
            continue
        for line, func in scan.writes:
            if (rel, func) in NOT_SOUL_MAP_WEIGHTS:
                continue
            if (rel, func) in GUARDED:
                found.add((rel, func))
            else:
                offenders.append(f"{rel}:{line} writes a weight key inside {func}()")
    return found, sorted(offenders)


def test_every_weight_write_goes_through_a_guarded_primitive():
    found, offenders = scan_weight_writers()
    assert not offenders, (
        "weight writes outside the guarded primitives (route them through one, or guard the new writer "
        "with learning_frozen() and add it to GUARDED):\n" + "\n".join(offenders)
    )
    assert found == GUARDED, f"GUARDED is out of date: missing {sorted(GUARDED - found)}, extra {sorted(found - GUARDED)}"
