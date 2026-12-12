# Listener heartbeat stop model (#1704)

Small TLA+ model of `_touch_listener_heartbeat` vs `_clear_listener_heartbeat`
under `_heartbeat_file_lock` in `internal/message_intel/listener_service.py`.

## Property

`AfterStopClearedNoHeartbeat`: once Clear has run, `heartbeat_exists` stays false.

## Proof the past bug is visible

Broken spec (stop check outside the lock) — TLC reports a violation:

```text
BrokenBeginTouch → Stop → Clear → BrokenEnterLock → BrokenReplace
```

with `cleared = TRUE` and `heartbeat_exists = TRUE` at the end.

Fixed spec (check inside the lock) — TLC finds no error (6 distinct states).

## Run

Needs Java 11+ and [tla2tools.jar](https://github.com/tlaplus/tlaplus/releases):

```sh
export TLA2TOOLS=/path/to/tla2tools.jar
java -cp "$TLA2TOOLS" tlc2.TLC -config formal/listener_heartbeat_stop/HeartbeatStopBroken.cfg formal/listener_heartbeat_stop/HeartbeatStop.tla
java -cp "$TLA2TOOLS" tlc2.TLC -config formal/listener_heartbeat_stop/HeartbeatStopFixed.cfg formal/listener_heartbeat_stop/HeartbeatStop.tla
```

Or use the pstack `/statechart` skill with `--view formal/listener_heartbeat_stop/view.mjs`.

CI enforces the production fence via
`tests/test_message_intel_harden.py::test_heartbeat_stop_check_runs_inside_the_file_lock`
and freezes the design via `tests/test_listener_heartbeat_stop_model.py` (no Java required).

This checks the model, not that every future Python edit matches it. When you change the stop/touch fence, update the model and the Python twin together.
