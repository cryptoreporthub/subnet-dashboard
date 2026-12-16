"""FAIL-CLOSED (B) (#1728): with LEARNING_FREEZE=on, scenario memory and pump calibration stop learning.

Each writer runs against tmp files. The `off` control proves the same call writes, so a frozen test cannot
pass vacuously. The `on` run asserts the files are byte-identical and `learning_frozen skip` is logged.
tests/conftest.py sets LEARNING_FREEZE=off for every test, so each test sets the flag explicitly.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from internal.council import resolver, scenario_memory
from internal.learning import pump_calibration, trail_bus

FREEZE = "LEARNING_FREEZE"
SKIP_PREFIX = "learning_frozen skip"
PID = "p1"


@pytest.fixture
def scen(tmp_path, monkeypatch):
    """A scenario file holding one pending scenario owned by prediction p1."""
    path = tmp_path / "scenario_memory.json"
    monkeypatch.setattr(scenario_memory, "SCENARIO_MEMORY_PATH", str(path))
    monkeypatch.setenv(FREEZE, "off")
    seeded = scenario_memory.add_scenario(name="seed", features={}, outcome=None, prediction_id=PID)
    assert path.exists() and seeded["id"]
    return SimpleNamespace(path=path, sid=seeded["id"], read=path.read_bytes)


@pytest.fixture
def pump(tmp_path, monkeypatch):
    """A pump_calibration.json that exists, with no graded pump evidence (so n < min_sample)."""
    path = tmp_path / "pump_calibration.json"
    monkeypatch.setattr(pump_calibration, "CALIBRATION_PATH", str(path))
    from internal.learning import pump_lead_stats

    monkeypatch.setattr(pump_lead_stats, "build_pump_desk_trust", lambda *a, **k: {})
    monkeypatch.setattr(pump_lead_stats, "pump_evidence_snapshot", lambda *a, **k: {})
    monkeypatch.setenv(FREEZE, "off")
    pump_calibration.save_calibration(pump_calibration.default_calibration())
    return SimpleNamespace(path=path, read=path.read_bytes)


@pytest.fixture(autouse=True)
def quiet_world(monkeypatch, caplog):
    monkeypatch.setattr(trail_bus, "emit_scenario_tagged", lambda *a, **k: None)
    monkeypatch.setattr(resolver, "_cycle_writes_revoked_safe", lambda: False)
    caplog.set_level(logging.INFO)


def skip_lines(caplog):
    return [m for m in (r.getMessage() for r in caplog.records) if m.startswith(SKIP_PREFIX)]


PRED = {"id": PID, "name": "seed", "netuid": 7, "direction": "up", "predicted_pct": 5.0, "horizon_type": "day"}
PUMP_ROW = {"id": "pump-1", "correct": True, "signal_snapshot": {"volume_intensity": 0.9, "buy_ratio": 0.8}}
UNGRADED_PUMP_ROW = {
    "id": "pump-1",
    "signal_snapshot": PUMP_ROW["signal_snapshot"],
    "netuid": 7,
    "direction": "up",
    "predicted_pct": 2.0,
    "reference_price": 100.0,
    "pick_source": "pump_lead",
}


def _add(): return scenario_memory.add_scenario(name="new", features={}, outcome=None, prediction_id="p2")


def _update(sid): return scenario_memory.update_outcome(sid, "correct", metadata={"prediction_id": PID})


def _stamps(sid): return scenario_memory.apply_stamps([(sid, "correct", {"prediction_id": PID})])


def _record():
    return scenario_memory.record_outcome(
        name="seed", outcome="correct", features={}, metadata={"prediction_id": PID}
    )


WRITERS = {
    "add_scenario": lambda sc: _add(),
    "update_outcome": lambda sc: _update(sc.sid),
    "apply_stamps": lambda sc: _stamps(sc.sid),
    "record_outcome": lambda sc: _record(),
}


# ---------------------------------------------------------------- 1 and 4. scenario_memory writers


@pytest.mark.parametrize("name", list(WRITERS))
def test_scenario_writer_frozen_leaves_file_byte_identical(scen, monkeypatch, caplog, name):
    before = scen.read()
    monkeypatch.setenv(FREEZE, "on")
    caplog.clear()
    WRITERS[name](scen)
    assert scen.read() == before, f"LEARNING_FREEZE=on: {name} changed the scenario file"
    assert skip_lines(caplog), f"LEARNING_FREEZE=on: {name} must log '{SKIP_PREFIX}'"


@pytest.mark.parametrize("name", list(WRITERS))
def test_scenario_writer_unfrozen_control_writes(scen, monkeypatch, caplog, name):
    before = scen.read()
    monkeypatch.setenv(FREEZE, "off")
    caplog.clear()
    WRITERS[name](scen)
    assert scen.read() != before, f"control: {name} must write with LEARNING_FREEZE=off"
    assert not skip_lines(caplog)


# ---------------------------------------------------------------- 2. pump_calibration primitive


def _via_primitive(): return pump_calibration.maybe_adapt_after_resolve(prediction=dict(PUMP_ROW))


def _via_effect():
    from internal.council import learning_effects

    return learning_effects._pump_calibration(dict(PUMP_ROW))


@pytest.mark.parametrize("call", [_via_primitive, _via_effect], ids=["primitive", "learning_effects"])
def test_pump_calibration_frozen_leaves_file_unchanged(pump, monkeypatch, caplog, call):
    before = pump.read()
    monkeypatch.setenv(FREEZE, "on")
    caplog.clear()
    call()
    assert pump.read() == before, "LEARNING_FREEZE=on: pump_calibration.json changed"
    assert skip_lines(caplog), f"LEARNING_FREEZE=on: must log '{SKIP_PREFIX}'"


@pytest.mark.parametrize("call", [_via_primitive, _via_effect], ids=["primitive", "learning_effects"])
def test_pump_calibration_unfrozen_control_writes(pump, monkeypatch, caplog, call):
    before = pump.read()
    monkeypatch.setenv(FREEZE, "off")
    caplog.clear()
    call()
    assert pump.read() != before, "control: the pump calibration must write with LEARNING_FREEZE=off"
    assert not skip_lines(caplog)


# ---------------------------------------------------------------- 3. resolver effects


def _scenario_effect(): return resolver._record_scenario_outcome(dict(PRED), 4.0, "hit", True, "quant")


def _pump_effect(): return resolver._adapt_pump_calibration(dict(PUMP_ROW))


def test_resolver_effects_frozen_apply_without_writing(scen, pump, monkeypatch, caplog):
    scen_before, pump_before = scen.read(), pump.read()
    monkeypatch.setenv(FREEZE, "on")
    caplog.clear()

    # APPLIED (not SKIPPED) is what keeps "scenario" / "pump" out of learning_effects.pending
    # (resolver.py resolve_prediction stamps pending for any other result).
    assert _scenario_effect() is resolver.EffectResult.APPLIED
    assert _pump_effect() is resolver.EffectResult.APPLIED

    assert scen.read() == scen_before, "LEARNING_FREEZE=on: _record_scenario_outcome changed the scenario file"
    assert pump.read() == pump_before, "LEARNING_FREEZE=on: _adapt_pump_calibration changed pump_calibration.json"
    assert skip_lines(caplog), f"no '{SKIP_PREFIX}' line was logged"


@pytest.mark.parametrize(
    "row, effect",
    [
        (UNGRADED_PUMP_ROW, "pump"),
        (dict(PRED, reference_price=100.0), "scenario"),
    ],
    ids=["pump", "scenario"],
)
def test_resolve_prediction_frozen_leaves_no_effect_pending(scen, pump, monkeypatch, caplog, row, effect):
    """A frozen effect must not stay in learning_effects.pending, or recovery retries it forever."""
    applied = resolver.EffectResult.APPLIED
    monkeypatch.setattr(resolver, "_stamp_and_nudge_expert", lambda *a, **k: ("quant", applied))
    monkeypatch.setattr(resolver, "_apply_impact_guarded", lambda *a, **k: applied)
    monkeypatch.setattr(resolver, "_nudge_signal_weights", lambda *a, **k: applied)
    monkeypatch.setattr(resolver, "_ensure_subnet_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(resolver, "atomic_finalize_resolution", lambda *a, **k: None)
    scen_before, pump_before = scen.read(), pump.read()
    monkeypatch.setenv(FREEZE, "on")
    caplog.clear()

    resolved = resolver.resolve_prediction(row, current_price=105.0)

    assert skip_lines(caplog), f"the frozen {effect} effect never ran: no '{SKIP_PREFIX}' line was logged"
    pending = (resolved.get("learning_effects") or {}).get("pending") or []
    assert effect not in pending, f"LEARNING_FREEZE=on left {effect!r} pending: {pending}"
    assert scen.read() == scen_before and pump.read() == pump_before


def test_resolver_effects_unfrozen_control_writes(scen, pump, monkeypatch):
    scen_before, pump_before = scen.read(), pump.read()
    monkeypatch.setenv(FREEZE, "off")
    assert _scenario_effect() is resolver.EffectResult.APPLIED
    assert _pump_effect() is resolver.EffectResult.APPLIED
    assert scen.read() != scen_before, "control: the scenario outcome must write with LEARNING_FREEZE=off"
    assert pump.read() != pump_before, "control: the pump calibration must write with LEARNING_FREEZE=off"


# ---------------------------------------------------------------- prediction_loop: frozen add_scenario returns None


def test_pick_link_logs_no_warning_when_add_scenario_returns_none(scen, monkeypatch, caplog):
    from internal.council import state_vector
    from internal.learning import prediction_loop

    monkeypatch.setattr(state_vector, "_scenario_tags", lambda *a, **k: {})
    monkeypatch.setattr(state_vector, "_compute_technical_indicators", lambda *a, **k: {})
    monkeypatch.setattr(scenario_memory, "add_scenario", lambda *a, **k: None)
    caplog.clear()

    linked = prediction_loop._link_scenario_memory(
        {"id": "p-new", "netuid": 7, "name": "X", "direction": "up"}, {"netuid": 7, "name": "X"}, {}
    )

    assert linked is None
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert not warnings, f"a frozen add_scenario (None) must not log a warning: {warnings}"
