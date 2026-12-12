---
name: verify-listener-heartbeat-stop
description: Re-check the #1704 listener heartbeat stop-vs-touch fence with the TLA+ model and the CI Python twin. Use when editing _touch_listener_heartbeat, _clear_listener_heartbeat, or stop joins in internal/message_intel/listener_service.py.
---

# Verify listener heartbeat stop

## When

Any change to heartbeat write/clear, `_heartbeat_file_lock`, or stop/join of the heartbeat loop in `internal/message_intel/listener_service.py`.

## Commands

1. Production fence (always — this is what catches a real `listener_service.py` regression):

```sh
python -m pytest tests/test_message_intel_harden.py::test_heartbeat_stop_check_runs_inside_the_file_lock -q
```

2. CI twin / design freeze (always):

```sh
python -m pytest tests/test_listener_heartbeat_stop_model.py -q
```

`test_broken_touch_reaches_heartbeat_after_clear` must still **pass** — it asserts the broken algorithm reaches bad states. `test_fixed_touch_never_rewrites_after_clear` must pass with an empty bad set.

3. TLA+ (when Java + tla2tools.jar are available):

```sh
export TLA2TOOLS=/path/to/tla2tools.jar
java -cp "$TLA2TOOLS" tlc2.TLC -config formal/listener_heartbeat_stop/HeartbeatStopBroken.cfg formal/listener_heartbeat_stop/HeartbeatStop.tla
# expect: Invariant AfterStopClearedNoHeartbeat is violated
java -cp "$TLA2TOOLS" tlc2.TLC -config formal/listener_heartbeat_stop/HeartbeatStopFixed.cfg formal/listener_heartbeat_stop/HeartbeatStop.tla
# expect: No error has been found
```

Optional chart: pstack `/statechart` on `HeartbeatStop.tla` with `--view formal/listener_heartbeat_stop/view.mjs`.

## Coverage record

- Code: `_touch_listener_heartbeat`, `_clear_listener_heartbeat`, `_heartbeat_file_lock` in `internal/message_intel/listener_service.py`
- Model sync commit: update this line when you confirm the model still matches the code after a fence change — last confirmed at `d88d0e5fff4133330e9963445d11657be687092d` (pre-cardinality pin); re-confirm after fence edits.

## Honesty

A pass covers the small model (stop event, clear, touch PC, one lock). It does not prove the full listener/watchdog lifecycle or that the Python source still matches the model after an unrelated edit.
