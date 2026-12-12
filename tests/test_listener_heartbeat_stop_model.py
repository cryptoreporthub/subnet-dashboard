"""Exhaustive model of the #1704 heartbeat stop race (design freeze).

Mirrors formal/listener_heartbeat_stop/HeartbeatStop.tla. The broken
algorithm (stop check outside the file lock) reaches a state where the
heartbeat file exists after Clear. The fixed algorithm (check inside the
lock) never does.

This is a hand-written twin of the algorithm, not a driver of
listener_service.py. Production fence is
tests/test_message_intel_harden.py::test_heartbeat_stop_check_runs_inside_the_file_lock.
Re-check invariants with tlc2.TLC (see formal/listener_heartbeat_stop/README.md);
the statechart skill only renders charts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Tuple


@dataclass(frozen=True)
class State:
    stop_set: bool
    cleared: bool
    heartbeat_exists: bool
    touch_pc: int
    lock_held: bool


def _ok_after_clear(s: State) -> bool:
    return (not s.cleared) or (not s.heartbeat_exists)


def _successors_broken(s: State) -> Iterable[State]:
    if not s.stop_set:
        yield State(True, s.cleared, s.heartbeat_exists, s.touch_pc, s.lock_held)
    if s.stop_set and not s.cleared and not s.lock_held:
        yield State(s.stop_set, True, False, s.touch_pc, s.lock_held)
    if s.touch_pc == 0 and not s.stop_set:
        yield State(s.stop_set, s.cleared, s.heartbeat_exists, 1, s.lock_held)
    if s.touch_pc == 1 and not s.lock_held:
        yield State(s.stop_set, s.cleared, s.heartbeat_exists, 2, True)
    if s.touch_pc == 2 and s.lock_held:
        yield State(s.stop_set, s.cleared, True, 0, False)


def _successors_fixed(s: State) -> Iterable[State]:
    if not s.stop_set:
        yield State(True, s.cleared, s.heartbeat_exists, s.touch_pc, s.lock_held)
    if s.stop_set and not s.cleared and not s.lock_held:
        yield State(s.stop_set, True, False, s.touch_pc, s.lock_held)
    if s.touch_pc == 0 and not s.lock_held:
        yield State(s.stop_set, s.cleared, s.heartbeat_exists, 2, True)
    if s.touch_pc == 2 and s.lock_held:
        hb = s.heartbeat_exists if s.stop_set else True
        yield State(s.stop_set, s.cleared, hb, 0, False)


def _explore(successors) -> Tuple[List[State], List[State]]:
    init = State(False, False, True, 0, False)
    seen = {init}
    queue = [init]
    bad: List[State] = []
    while queue:
        cur = queue.pop()
        if not _ok_after_clear(cur):
            bad.append(cur)
        for nxt in successors(cur):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return list(seen), bad


# Documented Broken counterexample end state (README / TLC path).
BROKEN_END = State(True, True, True, 0, False)


def test_broken_touch_reaches_heartbeat_after_clear():
    """Proof the past bug is visible: BrokenBeginTouch outside the lock."""
    states, bad = _explore(_successors_broken)
    assert len(states) == 10, f"Broken state count drifted: {len(states)}"
    assert BROKEN_END in bad, (
        "Broken model should reach heartbeat_exists after cleared "
        "(the #1704 race). If this is missing, the model no longer replays the bug."
    )


def test_fixed_touch_never_rewrites_after_clear():
    """The post-#1704 rule: check stop inside the file lock."""
    states, bad = _explore(_successors_fixed)
    assert len(states) == 6, f"Fixed state count drifted: {len(states)}"
    assert not bad, (
        "Fixed model must keep AfterStopClearedNoHeartbeat. Bad states: "
        + ", ".join(repr(s) for s in bad)
    )
