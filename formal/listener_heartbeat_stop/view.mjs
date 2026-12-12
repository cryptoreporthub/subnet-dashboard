/** Plain-English labels for HeartbeatStop.tla charts. */
export const title = "Listener heartbeat stop vs touch (#1704)";

export const state = (v) => {
  if (v.cleared && v.heartbeat_exists) return "BUG: heartbeat after clear";
  if (v.cleared) return "Stopped, cleared";
  if (v.stop_set) return "Stop set, clearing";
  if (v.touch_pc === 2) return "Touch in lock";
  if (v.touch_pc === 1) return "Touch checked outside lock";
  if (v.heartbeat_exists) return "Running with heartbeat";
  return "Running, no heartbeat";
};

export const step = (action) => {
  const labels = {
    Stop: "stop event set",
    Clear: "clear heartbeat under lock",
    BrokenBeginTouch: "touch checks stop outside lock",
    BrokenEnterLock: "broken touch takes file lock",
    BrokenReplace: "broken touch rewrites heartbeat",
    FixedEnterLock: "fixed touch takes file lock",
    FixedReplaceOrSkip: "fixed touch writes or skips under lock",
    Done: "idle after stop",
  };
  return labels[action] || null;
};

export const group = (v) => (v.cleared && v.heartbeat_exists ? "bug" : "ok");
export const colors = { bug: "orange", ok: "teal" };
