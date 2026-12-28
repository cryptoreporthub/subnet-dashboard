"""#1538 PR 1: a pump scan reads and writes the pattern file once, not once per subnet."""

from __future__ import annotations

import copy

import pytest

import internal.pump.pattern_ledger as patterns
import internal.pump.state as pump_state

SUBNETS = 5


@pytest.fixture
def ledger_io(tmp_path, monkeypatch):
    monkeypatch.setattr(patterns, "STATE_PATH", str(tmp_path / "patterns.json"))
    monkeypatch.setattr(pump_state, "_resolve_path", lambda path=None: str(tmp_path / "ladder.json"))
    monkeypatch.setattr(pump_state, "apply_phase_transitions", lambda transitions, data: {})
    monkeypatch.setattr("internal.learning.pump_alert._resolve_owner_wallet", lambda nu, row: None)
    monkeypatch.setattr("internal.pump.scheduler.record_ladder_scan_run", lambda result: None)
    monkeypatch.setattr("internal.subnet_names.display_name_for_netuid", lambda *args, **kwargs: "S")
    calls = {"read": 0, "write": 0}
    load, save = patterns.load_ledger, patterns.save_ledger

    def counted_load(path=None):
        calls["read"] += 1
        return load(path)

    def counted_save(data, path=None):
        calls["write"] += 1
        save(data, path)

    monkeypatch.setattr(patterns, "load_ledger", counted_load)
    monkeypatch.setattr(patterns, "save_ledger", counted_save)
    return calls


def _rows(price):
    return [{"netuid": n, "name": f"S{n}", "price": price + n} for n in range(1, SUBNETS + 1)]


def test_scan_reads_and_writes_the_pattern_file_once(ledger_io):
    for price in (1.0, 1.2):
        ledger_io.update(read=0, write=0)
        assert pump_state._scan_all_subnets_locked(signal_rows=_rows(price))["ok"]
        assert ledger_io == {"read": 1, "write": 1}

    saved = patterns.load_ledger()["subnets"]
    assert {n: saved[str(n)]["last_price"] for n in range(1, SUBNETS + 1)} == {
        n: 1.2 + n for n in range(1, SUBNETS + 1)
    }


def test_page_payloads_read_the_pattern_file_once(ledger_io):
    pump_state._scan_all_subnets_locked(signal_rows=_rows(1.0))

    ledger_io["read"] = 0
    assert len(pump_state._build_ladder_payload()["subnets"]) == SUBNETS
    assert ledger_io["read"] == 1

    ledger_io["read"] = 0
    assert len(patterns.active_patterns()) == SUBNETS
    assert ledger_io["read"] == 1


def test_only_the_newest_transition_keeps_its_signals(ledger_io):
    old = {"from_phase": "DORMANT", "to_phase": "WARMING", "signals": {"price": 1}}
    state = {"subnets": {"1": {"netuid": 1, "phase": "DORMANT", "transitions": [copy.deepcopy(old) for _ in range(3)]}}}

    pump_state.transition_subnet(state, {"netuid": 1, "name": "S1", "price": 2.0})

    transitions = state["subnets"]["1"]["transitions"]
    assert [("signals" in t) for t in transitions] == [False] * (len(transitions) - 1) + [True]
    assert transitions[0]["to_phase"] == "WARMING"


def test_scan_saves_the_ladder_when_the_pattern_save_fails(ledger_io, monkeypatch):
    def disk_full(data, path=None):
        raise OSError("disk full")

    monkeypatch.setattr(patterns, "save_ledger", disk_full)
    assert pump_state._scan_all_subnets_locked(signal_rows=_rows(1.0))["ok"]
    assert len(pump_state.load_state()["subnets"]) == SUBNETS


def test_re_pump_prob_scores_the_ledger_it_is_given(ledger_io):
    segments = [
        {"direction": "up", "duration_min": 100, "magnitude_pct": 30.0},
        {"direction": "down", "duration_min": 100, "magnitude_pct": -10.0},
        {"direction": "up", "duration_min": 100, "magnitude_pct": 30.0},
    ]
    ledger = {"subnets": {"7": {"segments": segments}}}
    assert patterns.re_pump_prob_from_pattern(7, ledger=ledger) == 0.814