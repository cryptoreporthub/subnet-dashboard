"""Background social listeners (Telegram) — Phase M / §17.F6."""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Literal, NamedTuple, Optional

BackfillOutcome = Literal["skipped_throttle", "not_ready", "failed", "ok"]


class BackfillRecovery(NamedTuple):
    outcome: BackfillOutcome
    generation: int
    listener: Any

logger = logging.getLogger(__name__)

_listener: Any = None
_heartbeat_stop: Optional[Any] = None
_heartbeat_thread: Optional[Any] = None
_retired_heartbeat_threads: list = []
_retired_watchdog_threads: list = []
_watchdog_stop: Optional[Any] = None
_watchdog_thread: Optional[Any] = None
_last_backfill_attempt: float = 0.0
_last_backfill_outcome: Optional[BackfillOutcome] = None
_last_backfill_outcome_at: float = 0.0
_lifecycle_lock = threading.Lock()
# Leaf lock for loop-thread handles. Taken under _lifecycle_lock, never the reverse,
# and never held across a join.
_loop_lock = threading.Lock()
# Leaf lock for the heartbeat file. Nothing run under it may take _lifecycle_lock or
# _loop_lock; its critical sections hold only os.replace or os.remove.
_heartbeat_file_lock = threading.Lock()
# Per-thread handle to the watchdog's stop event, so a pass that was told to stop
# cannot create a listener or touch the heartbeat after shutdown.
_watchdog_tls = threading.local()
_backfill_lock = threading.Lock()
_listener_generation: int = 0
_forced_backfill_generation: int = -1
_forced_backfill_listener_id: int = 0
_forced_backfill_listener: Any = None
_forced_backfill_outcome: Optional[BackfillOutcome] = None
_forced_backfill_outcome_at: float = 0.0
_pending_start_backfill: bool = False
_feed_stale_watchdog_strikes: int = 0
_watchdog_strike_generation: int = -1
_watchdog_strike_listener_id: int = 0
_test_reached_after_recovery: Optional[Any] = None
_test_pause_after_recovery: Optional[Any] = None
_test_reached_before_strike_increment: Optional[Any] = None
_test_pause_before_strike_increment: Optional[Any] = None
_test_reached_before_strike_clear: Optional[Any] = None
_test_pause_before_strike_clear: Optional[Any] = None
_test_reached_before_restart: Optional[Any] = None
_test_pause_before_restart: Optional[Any] = None
_DEFAULT_HEARTBEAT = "data/.message_intel_listener"


def _watchdog_pass_fenced() -> bool:
    """True on a watchdog thread whose stop event is set. Read-only, takes no lock."""
    stop = getattr(_watchdog_tls, "stop", None)
    return stop is not None and stop.is_set()


def _heartbeat_path() -> str:
    return os.environ.get("MESSAGE_INTEL_LISTENER_HEARTBEAT", _DEFAULT_HEARTBEAT)


def _listener_enabled() -> bool:
    return os.environ.get("MESSAGE_INTEL_LISTENER", "auto").strip().lower() not in (
        "off",
        "false",
        "0",
        "no",
    )


def _telethon_available() -> bool:
    try:
        from message_intel.telegram_listener import HAS_TELETHON

        return bool(HAS_TELETHON)
    except Exception:
        return False


def _has_telegram_creds() -> bool:
    return bool(os.environ.get("TELEGRAM_API_ID") and os.environ.get("TELEGRAM_API_HASH"))


def _worker_heavy_enabled() -> bool:
    from internal.run_mode import worker_heavy_feeds_enabled

    return worker_heavy_feeds_enabled()


def _has_session_file() -> bool:
    from internal.message_intel.session import has_telegram_session

    return has_telegram_session()


def _touch_listener_heartbeat(stop_event: Optional[Any] = None) -> None:
    """Write the heartbeat atomically. With stop_event, skip the write once it is set."""
    if stop_event is not None and stop_event.is_set():
        return
    path = _heartbeat_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload: Dict[str, Any] = {
        "pid": os.getpid(),
        "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if _listener is not None:
        payload["group_connected"] = bool(getattr(_listener, "group_connected", False))
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".hb.", suffix=".tmp")
    replaced = False
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8", closefd=False) as fh:
                json.dump(payload, fh)
                fh.flush()
        finally:
            os.close(fd)
        os.chmod(tmp, 0o644)
        with _heartbeat_file_lock:
            if stop_event is None or not stop_event.is_set():
                os.replace(tmp, path)
                replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _clear_listener_heartbeat() -> None:
    try:
        with _heartbeat_file_lock:
            os.remove(_heartbeat_path())
    except FileNotFoundError:
        pass
    except Exception as exc:
        logger.debug("listener heartbeat clear failed: %s", exc)


def _heartbeat_group_connected() -> bool:
    try:
        with open(_heartbeat_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict) and "group_connected" in raw:
            return bool(raw.get("group_connected"))
    except Exception:
        pass
    return False


def _heartbeat_age_seconds() -> Optional[float]:
    try:
        with open(_heartbeat_path(), "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict) or not raw.get("ts"):
            return None
        ts = datetime.fromisoformat(str(raw["ts"]).replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - ts.astimezone(timezone.utc)).total_seconds()
    except Exception:
        return None


def _listener_alive_cross_process(*, max_age_seconds: int = 120) -> bool:
    age = _heartbeat_age_seconds()
    return age is not None and age <= max_age_seconds


def _listener_thread_alive(listener: Any = None) -> bool:
    """Thread liveness — do not treat _running=False (post-stop) as terminated."""
    target = listener if listener is not None else _listener
    if target is None:
        return False
    thread = getattr(target, "_thread", None)
    if thread is None:
        return False
    return thread.is_alive()


def _listener_running_for(listener: Any) -> bool:
    """Whether a specific listener instance is actively ingesting."""
    if listener is None or not _listener_thread_alive(listener):
        return False
    return bool(getattr(listener, "_running", False))


def _listener_running_local() -> bool:
    """Listener actively ingesting (running flag + worker thread alive)."""
    return _listener_running_for(_listener)


def _feed_stale_threshold_seconds() -> float:
    try:
        return float(os.environ.get("TELEGRAM_FEED_STALE_SECONDS", "7200"))
    except ValueError:
        return 7200.0


def _backfill_interval_seconds() -> float:
    try:
        return float(os.environ.get("TELEGRAM_BACKFILL_INTERVAL_SECONDS", "1800"))
    except ValueError:
        return 1800.0


def _feed_stale_restart_grace_seconds() -> float:
    """Age before feed_stale may trigger recovery (default 90m)."""
    try:
        return float(os.environ.get("TELEGRAM_FEED_STALE_RESTART_SECONDS", "5400"))
    except ValueError:
        return 5400.0


def _feed_stale_watchdog_strikes_required() -> int:
    try:
        return max(1, int(os.environ.get("TELEGRAM_FEED_STALE_WATCHDOG_STRIKES", "2")))
    except ValueError:
        return 2


def _feed_stale_fields() -> Dict[str, Any]:
    from internal.message_intel.store import live_stats

    stats = live_stats()
    age = stats.get("last_message_age_seconds")
    threshold = _feed_stale_threshold_seconds()
    stale = age is not None and float(age) > threshold
    out: Dict[str, Any] = {}
    if stats.get("last_message_at"):
        out["last_message_at"] = stats["last_message_at"]
    if age is not None:
        out["last_message_age_seconds"] = age
    out["feed_stale"] = stale
    return out


def _gap_backfill_seconds() -> float:
    try:
        return float(os.environ.get("TELEGRAM_GAP_BACKFILL_SECONDS", "1800"))
    except ValueError:
        return 1800.0


def _listener_backfill_ready() -> bool:
    """Telethon client + resolved group entity required before gap backfill."""
    if _listener is None or not _listener_running_local():
        return False
    if not bool(getattr(_listener, "group_connected", False)):
        return False
    if getattr(_listener, "_monitor_entity", None) is None:
        return False
    if not getattr(_listener, "_loop", None) or not getattr(_listener, "_client", None):
        return False
    return True


def _clear_forced_backfill_cache() -> None:
    global _forced_backfill_generation, _forced_backfill_listener_id, _forced_backfill_listener
    global _forced_backfill_outcome, _forced_backfill_outcome_at
    _forced_backfill_generation = -1
    _forced_backfill_listener_id = 0
    _forced_backfill_listener = None
    _forced_backfill_outcome = None
    _forced_backfill_outcome_at = 0.0


def _bump_listener_generation_unlocked() -> int:
    """Bump generation and reset watchdog strikes; caller must hold _lifecycle_lock."""
    global _listener_generation, _feed_stale_watchdog_strikes
    global _watchdog_strike_generation, _watchdog_strike_listener_id
    _listener_generation += 1
    _clear_forced_backfill_cache()
    _feed_stale_watchdog_strikes = 0
    _watchdog_strike_generation = _listener_generation
    _watchdog_strike_listener_id = id(_listener) if _listener is not None else 0
    return _listener_generation


def _bump_listener_generation() -> int:
    with _lifecycle_lock:
        return _bump_listener_generation_unlocked()


def _recovery_fenced_under_lock(recovery: BackfillRecovery) -> bool:
    return (
        recovery.listener is not None
        and _listener is recovery.listener
        and _listener_generation == recovery.generation
    )


def _try_increment_watchdog_strike_locked(recovery: BackfillRecovery) -> Optional[int]:
    """Atomically validate recovery fence and increment strikes (lifecycle mutex)."""
    global _feed_stale_watchdog_strikes, _watchdog_strike_generation, _watchdog_strike_listener_id
    with _lifecycle_lock:
        if not _recovery_fenced_under_lock(recovery):
            return None
        gen = _listener_generation
        owner_id = id(_listener) if _listener is not None else 0
        if gen != _watchdog_strike_generation or owner_id != _watchdog_strike_listener_id:
            _feed_stale_watchdog_strikes = 0
            _watchdog_strike_generation = gen
            _watchdog_strike_listener_id = owner_id
        _feed_stale_watchdog_strikes += 1
        return _feed_stale_watchdog_strikes


def _watchdog_invocation_snapshot() -> BackfillRecovery:
    """Capture owner+generation at feed-stale watchdog entry (lifecycle mutex)."""
    with _lifecycle_lock:
        return BackfillRecovery("ok", _listener_generation, _listener)


def _maybe_fenced_clear_strikes_for_early_exit(invocation: BackfillRecovery) -> None:
    """Clear strikes only if invocation owner+gen still current (early watchdog exit)."""
    if invocation.listener is None:
        return
    reached = _test_reached_before_strike_clear
    if reached is not None:
        reached.set()
    pause = _test_pause_before_strike_clear
    if pause is not None:
        pause.wait(timeout=5)
    _try_clear_watchdog_strikes_locked(invocation)


def _try_clear_watchdog_strikes_locked(recovery: BackfillRecovery) -> bool:
    global _feed_stale_watchdog_strikes, _watchdog_strike_generation, _watchdog_strike_listener_id
    with _lifecycle_lock:
        if not _recovery_fenced_under_lock(recovery):
            return False
        _feed_stale_watchdog_strikes = 0
        _watchdog_strike_generation = _listener_generation
        _watchdog_strike_listener_id = id(_listener) if _listener is not None else 0
        return True


def _try_authorize_watchdog_restart_locked(recovery: BackfillRecovery, need: int) -> bool:
    """If fenced and strikes meet threshold, zero strikes; caller restarts outside lock."""
    global _feed_stale_watchdog_strikes, _watchdog_strike_generation, _watchdog_strike_listener_id
    with _lifecycle_lock:
        if not _recovery_fenced_under_lock(recovery):
            return False
        if _feed_stale_watchdog_strikes < need:
            return False
        _feed_stale_watchdog_strikes = 0
        _watchdog_strike_generation = _listener_generation
        _watchdog_strike_listener_id = id(_listener) if _listener is not None else 0
        return True


def _sync_watchdog_strikes_to_listener_owner() -> None:
    """Strike count applies only to the current listener generation/identity."""
    global _feed_stale_watchdog_strikes, _watchdog_strike_generation, _watchdog_strike_listener_id
    with _lifecycle_lock:
        gen = _listener_generation
        owner_id = id(_listener) if _listener is not None else 0
        if gen != _watchdog_strike_generation or owner_id != _watchdog_strike_listener_id:
            _feed_stale_watchdog_strikes = 0
            _watchdog_strike_generation = gen
            _watchdog_strike_listener_id = owner_id


def _listener_join_timeout_seconds() -> float:
    try:
        return float(os.environ.get("MESSAGE_INTEL_LISTENER_JOIN_SECONDS", "30"))
    except ValueError:
        return 30.0


def _attempt_listener_backfill_unlocked(*, force: bool = False) -> BackfillOutcome:
    """Run trigger_backfill when ready; throttle only applies to non-forced attempts."""
    global _last_backfill_attempt, _last_backfill_outcome, _last_backfill_outcome_at
    import time

    now = time.time()
    if not force and now - _last_backfill_attempt < _backfill_interval_seconds():
        return "skipped_throttle"
    if not _listener_backfill_ready():
        return "not_ready"

    stats = _feed_stale_fields()
    age = stats.get("last_message_age_seconds")
    threshold = _feed_stale_threshold_seconds()
    if age is not None and float(age) <= threshold and not force:
        return "skipped_throttle"

    _last_backfill_attempt = now
    ok = bool(_listener.trigger_backfill())
    outcome: BackfillOutcome = "ok" if ok else "failed"
    _last_backfill_outcome = outcome
    _last_backfill_outcome_at = now
    logger.info(
        "telegram backfill age=%s outcome=%s force=%s",
        age if age is not None else "none",
        outcome,
        force,
    )
    return outcome


def _recovery_fenced(recovery: BackfillRecovery) -> bool:
    with _lifecycle_lock:
        return _recovery_fenced_under_lock(recovery)


def _attempt_listener_backfill_with_recovery(*, force: bool = False) -> BackfillRecovery:
    """Single-flight for all backfill attempts; force only bypasses throttle interval."""
    global _forced_backfill_generation, _forced_backfill_listener_id, _forced_backfill_listener
    global _forced_backfill_outcome, _forced_backfill_outcome_at
    import time

    with _backfill_lock:
        start_gen = _listener_generation
        start_listener = _listener
        if force:
            now = time.time()
            owner_id = id(start_listener) if start_listener is not None else 0
            if (
                _forced_backfill_generation == start_gen
                and _forced_backfill_listener_id == owner_id
                and _forced_backfill_listener is start_listener
                and _forced_backfill_outcome in ("ok", "failed")
                and now - _forced_backfill_outcome_at < 45.0
            ):
                return BackfillRecovery(
                    _forced_backfill_outcome,
                    _forced_backfill_generation,
                    _forced_backfill_listener,
                )
        outcome = _attempt_listener_backfill_unlocked(force=force)
        if force and outcome in ("ok", "failed"):
            if _listener_generation == start_gen and _listener is start_listener:
                _forced_backfill_generation = start_gen
                _forced_backfill_listener_id = id(start_listener) if start_listener else 0
                _forced_backfill_listener = start_listener
                _forced_backfill_outcome = outcome
                _forced_backfill_outcome_at = time.time()
            else:
                outcome = "not_ready"
        return BackfillRecovery(outcome, start_gen, start_listener)


def _attempt_listener_backfill(*, force: bool = False) -> BackfillOutcome:
    return _attempt_listener_backfill_with_recovery(force=force).outcome


def _maybe_backfill_if_quiet() -> None:
    """Backfill when listener is up but the group has gone quiet (gap < stale threshold)."""
    if _listener is None or not _listener_running_local():
        return
    stats = _feed_stale_fields()
    age = stats.get("last_message_age_seconds")
    if age is None:
        return
    age_f = float(age)
    gap = _gap_backfill_seconds()
    stale = _feed_stale_threshold_seconds()
    if age_f < gap or age_f >= stale:
        return
    outcome = _attempt_listener_backfill(force=False)
    if outcome in ("ok", "failed"):
        logger.info("telegram quiet-gap backfill age=%.0fs outcome=%s", age_f, outcome)


def _maybe_backfill_if_stale(*, force: bool = False) -> bool:
    """ponytail: periodic backfill when feed quiet — live handler misses disconnect gaps."""
    outcome = _attempt_listener_backfill(force=force)
    return outcome == "ok"


def _maybe_backfill_on_listener_start() -> None:
    """Gap-fill after listener start once entity/loop are ready (deferred from start())."""
    global _pending_start_backfill

    if not _pending_start_backfill:
        return
    if _listener is None or not _listener_running_local():
        return
    if not _listener_backfill_ready():
        return
    stats = _feed_stale_fields()
    age = stats.get("last_message_age_seconds")
    if age is None:
        return
    if float(age) < _gap_backfill_seconds():
        _pending_start_backfill = False
        return
    outcome = _attempt_listener_backfill(force=True)
    if outcome == "not_ready":
        return
    _pending_start_backfill = False
    if outcome in ("ok", "failed"):
        logger.info(
            "telegram listener-start backfill age=%.0fs outcome=%s",
            float(age),
            outcome,
        )


def _apply_feed_stale_recovery(recovery: BackfillRecovery, age: float) -> None:
    """Consume one forced recovery under owner/gen fence (strike + optional restart)."""
    if recovery.outcome in ("not_ready", "skipped_throttle"):
        return
    if recovery.outcome == "ok":
        if _recovery_fenced(recovery):
            fresh = _feed_stale_fields()
            if not fresh.get("feed_stale"):
                _try_clear_watchdog_strikes_locked(recovery)
        return
    if recovery.outcome != "failed":
        return

    reached = _test_reached_after_recovery
    if reached is not None:
        reached.set()
    pause = _test_pause_after_recovery
    if pause is not None:
        pause.wait(timeout=5)

    if not _recovery_fenced(recovery):
        return

    reached_strike = _test_reached_before_strike_increment
    if reached_strike is not None:
        reached_strike.set()
    pause_strike = _test_pause_before_strike_increment
    if pause_strike is not None:
        pause_strike.wait(timeout=5)

    strikes = _try_increment_watchdog_strike_locked(recovery)
    if strikes is None:
        return
    need = _feed_stale_watchdog_strikes_required()
    logger.warning(
        "listener feed_stale recovery strike=%s/%s age=%.0fs outcome=%s",
        strikes,
        need,
        float(age),
        recovery.outcome,
    )
    if strikes < need:
        return

    reached_restart = _test_reached_before_restart
    if reached_restart is not None:
        reached_restart.set()
    pause_restart = _test_pause_before_restart
    if pause_restart is not None:
        pause_restart.wait(timeout=5)

    if not _try_authorize_watchdog_restart_locked(recovery, need):
        return

    logger.warning(
        "message-intel listener feed_stale watchdog: restarting listener (age=%.0fs)",
        float(age),
    )
    try:
        restart_message_intel_listeners(expected_owner=recovery.listener)
    except Exception as exc:
        logger.warning("message-intel listener feed_stale watchdog: restart failed: %s", exc)


def _maybe_restart_listener_if_feed_stale() -> None:
    """Restart Telethon when thread+heartbeat look fine but ingest is silent (zombie MTProto)."""
    invocation = _watchdog_invocation_snapshot()

    if invocation.listener is None or not _listener_running_for(invocation.listener):
        _maybe_fenced_clear_strikes_for_early_exit(invocation)
        return
    _sync_watchdog_strikes_to_listener_owner()
    stats = _feed_stale_fields()
    if not stats.get("feed_stale"):
        _maybe_fenced_clear_strikes_for_early_exit(invocation)
        return
    age = stats.get("last_message_age_seconds")
    if age is None or float(age) < _feed_stale_restart_grace_seconds():
        return

    recovery = _attempt_listener_backfill_with_recovery(force=True)
    _apply_feed_stale_recovery(recovery, float(age))


def listener_status() -> Dict[str, Any]:
    """Honest listener health for APIs — no secrets, no fake 'live' without creds."""
    from internal.data_volume import needs_worker_volume_proxy

    if needs_worker_volume_proxy():
        try:
            from internal.worker_proxy import fetch_worker_json_sync

            remote = fetch_worker_json_sync("/api/message-intel/status")
            listener = remote.get("listener")
            if isinstance(listener, dict):
                return listener
        except Exception as exc:
            logger.debug("worker listener status proxy failed: %s", exc)

    enabled = _listener_enabled()
    has_creds = _has_telegram_creds()
    telethon = _telethon_available()
    worker_heavy = _worker_heavy_enabled()
    has_session = _has_session_file()
    running = _listener_running_local() or _listener_alive_cross_process()
    hint = None

    group_connected = False
    if _listener is not None:
        group_connected = bool(getattr(_listener, "group_connected", False))
    elif running and _listener_alive_cross_process():
        group_connected = _heartbeat_group_connected()

    if running:
        reason = "group_not_connected" if has_creds and not group_connected else "running"
    elif not enabled:
        reason = "disabled"
        hint = "Set MESSAGE_INTEL_LISTENER=auto after session bootstrap"
    elif not has_creds:
        reason = "missing_telegram_creds"
        hint = "Set TELEGRAM_API_ID and TELEGRAM_API_HASH (my.telegram.org)"
    elif not telethon:
        reason = "telethon_unavailable"
        hint = "Install telethon>=1.33.0 in the runtime image"
    elif not has_session:
        reason = "missing_session"
        hint = (
            "Run scripts/bootstrap_telegram_session.py locally, then set "
            "TELEGRAM_SESSION_STRING in Fly secrets (or save .session on the volume)"
        )
    elif os.path.isfile(_heartbeat_path()) and not running:
        reason = "listener_stopped"
        hint = "Listener thread stopped — watchdog will restart it automatically"
    else:
        reason = "idle_not_started"
        hint = "Listener should start on next worker boot; check fly logs for Telegram errors"

    try:
        from internal.message_intel.store import live_stats

        total_messages = int((live_stats() or {}).get("total_messages") or 0)
    except Exception:
        total_messages = 0
    desk_ready = total_messages > 5

    from internal.message_intel.session import string_session_parse_error, telegram_session_mode

    out = {
        "enabled": enabled,
        "has_creds": has_creds,
        "telethon_available": telethon,
        "worker_heavy": worker_heavy,
        "has_session": has_session,
        "running": running,
        "reason": reason,
        "live": bool(running and has_creds and group_connected),
        "desk_ready": desk_ready,
        "monitored_group": os.environ.get("TELEGRAM_GROUP", "officialsubnetsummer"),
        "group_connected": group_connected,
        "session_mode": telegram_session_mode(),
    }
    session_err = string_session_parse_error()
    if session_err:
        out["session_string_error"] = session_err
        if _has_session_file() and reason == "idle_not_started":
            out["ops_hint"] = (
                "Stale TELEGRAM_SESSION_STRING Fly secret — unset it to use volume .session "
                "or paste a fresh string from bootstrap_telegram_session.py"
            )
    if _listener is not None:
        title = getattr(_listener, "group_title", None)
        if title:
            out["group_title"] = title
        mode = getattr(_listener, "session_mode", None)
        if mode:
            out["active_session_mode"] = mode
        label = getattr(_listener, "telegram_user_label", None)
        if label:
            out["telegram_user"] = label
        err = getattr(_listener, "entity_resolve_error", None)
        if err:
            out["entity_resolve_error"] = err
        attempts = getattr(_listener, "entity_resolve_attempts", None)
        if attempts:
            out["entity_resolve_attempts"] = list(attempts)[-8:]
    if not group_connected and running and has_creds:
        err = out.get("entity_resolve_error") or ""
        if "unauthorized" in err.lower():
            out["ops_hint"] = (
                "Stale TELEGRAM_SESSION_STRING Fly secret — unset it to use volume .session "
                "or paste a fresh string from bootstrap_telegram_session.py"
            )
            out["hint"] = "Reconnecting to Telegram — session may need refresh."
        else:
            out["ops_hint"] = (
                "Listener thread up but group not resolved — check TELEGRAM_GROUP / TELEGRAM_GROUP_ID"
            )
            out["hint"] = "Connecting to Subnet Summers — group link is still resolving."
    elif hint:
        out["hint"] = hint
        if any(tok in hint for tok in ("TELEGRAM_", "MESSAGE_INTEL_", "bootstrap_telegram")):
            out["ops_hint"] = hint
            if "TELEGRAM_SESSION_STRING" in hint:
                out["hint"] = "Telegram session needed — graded messages will appear when connected."
            elif "TELEGRAM_API" in hint:
                out["hint"] = "Telegram credentials needed — desk runs from archive until connected."
            elif "MESSAGE_INTEL_LISTENER" in hint:
                out["hint"] = "Listener warming up — archive desk loads first."
            elif "bootstrap_telegram" in hint:
                out["hint"] = "Telegram session needed — graded messages will appear when connected."
    out.update(_feed_stale_fields())
    feed_stale = bool(out.get("feed_stale"))
    is_live = bool(out.get("live")) and not feed_stale
    if is_live:
        out["display_mode"] = "live"
    elif out.get("reason") == "listener_stopped" or (
        running and has_creds and not group_connected
    ):
        out["display_mode"] = "reconnecting"
    elif desk_ready:
        out["display_mode"] = "archive"
    else:
        out["display_mode"] = "warming"
    # Never advertise live when feed is stale (honest status rail).
    out["live"] = is_live
    return out


def _on_telegram_message(normalized: Dict[str, Any]) -> None:
    from internal.message_intel.engine import ingest_message

    try:
        ingest_message(normalized, snapshot_price=True)
        # Unfenced on purpose: _retire_listener clears the file only after the listener
        # join succeeds, and a timed-out join skips the clear.
        _touch_listener_heartbeat()
    except Exception as exc:
        logger.warning("Telegram ingest failed: %s", exc)


def _prune_retired_heartbeats_unlocked() -> None:
    _retired_heartbeat_threads[:] = [t for t in _retired_heartbeat_threads if t.is_alive()]


def _join_threads(threads: list, timeout: float) -> bool:
    """Join threads within one shared budget. True when none are left alive."""
    me = threading.current_thread()
    others = [t for t in threads if t is not me]
    if timeout > 0:
        deadline = time.monotonic() + timeout
        for thread in others:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
    return not any(t.is_alive() for t in others)


def _heartbeat_loop(stop: Any) -> None:
    global _heartbeat_stop, _heartbeat_thread
    try:
        while not stop.is_set():
            if not _listener_running_local():
                break
            try:
                _touch_listener_heartbeat(stop_event=stop)
                for step in (
                    _maybe_backfill_on_listener_start,
                    _maybe_backfill_if_quiet,
                    _maybe_backfill_if_stale,
                ):
                    if stop.is_set():
                        break
                    step()
            except Exception as exc:
                logger.debug("listener heartbeat refresh failed: %s", exc)
            if stop.wait(45):
                break
    finally:
        me = threading.current_thread()
        with _loop_lock:
            if _heartbeat_thread is me:
                _heartbeat_thread = None
                _heartbeat_stop = None
            if me in _retired_heartbeat_threads:
                _retired_heartbeat_threads.remove(me)


def _start_heartbeat_loop() -> None:
    """Keep cross-process status fresh while the listener thread is alive."""
    global _heartbeat_stop, _heartbeat_thread
    with _loop_lock:
        _prune_retired_heartbeats_unlocked()
        prior = _heartbeat_thread
        if prior is not None and prior.is_alive():
            if _heartbeat_stop is not None and not _heartbeat_stop.is_set():
                return
            _retired_heartbeat_threads.append(prior)
        stop = threading.Event()
        thread = threading.Thread(
            target=_heartbeat_loop, args=(stop,), daemon=True, name="mi-listener-heartbeat"
        )
        thread.start()
        _heartbeat_stop = stop
        _heartbeat_thread = thread


def _stop_heartbeat_loop(join_timeout: float = 0.0) -> bool:
    """Stop the heartbeat loop. True when no heartbeat thread is left alive."""
    global _heartbeat_stop, _heartbeat_thread
    with _loop_lock:
        if _heartbeat_stop is not None:
            _heartbeat_stop.set()
        if _heartbeat_thread is not None and _heartbeat_thread.is_alive():
            _retired_heartbeat_threads.append(_heartbeat_thread)
        _heartbeat_stop = None
        _heartbeat_thread = None
        _prune_retired_heartbeats_unlocked()
        pending = list(_retired_heartbeat_threads)
    return _join_threads(pending, join_timeout)


def _join_retired_heartbeats(timeout: float) -> None:
    """Bounded and non-fatal. Call with no lock held."""
    if timeout <= 0:
        return
    with _loop_lock:
        pending = list(_retired_heartbeat_threads)
    if not _join_threads(pending, timeout):
        logger.warning("message-intel heartbeat thread still running after %.1fs join", timeout)


def _stop_and_join_listener(listener: Any, join_timeout: Optional[float] = None) -> bool:
    """Stop one listener worker and join its thread (never hold lifecycle lock here)."""
    timeout = join_timeout if join_timeout is not None else _listener_join_timeout_seconds()
    try:
        listener.stop()
    except Exception as exc:
        logger.warning("Telegram listener stop failed: %s", exc)
    thread = getattr(listener, "_thread", None)
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.error(
                "message-intel listener retire failed: thread still alive after %.0fs; "
                "restart aborted to avoid dual Telegram sessions (retry on next watchdog tick)",
                timeout,
            )
            return False
    return True


def _retire_listener(
    join_timeout: Optional[float] = None,
    expected_owner: Any = None,
    heartbeat_join_timeout: float = 2.0,
) -> bool:
    """Stop listener, join its thread, and clear handles. Fail closed if join times out."""
    global _listener
    with _lifecycle_lock:
        if expected_owner is not None and _listener is not expected_owner:
            return False
        old = _listener
        _stop_heartbeat_loop()
        if old is None and heartbeat_join_timeout <= 0:
            _clear_listener_heartbeat()
            return True

    if old is None:
        _join_retired_heartbeats(heartbeat_join_timeout)
        with _lifecycle_lock:
            if _listener is None:
                _clear_listener_heartbeat()
        return True

    if not _stop_and_join_listener(old, join_timeout):
        return False

    _join_retired_heartbeats(heartbeat_join_timeout)
    with _lifecycle_lock:
        if _listener is not old:
            return True
        _listener = None
        _clear_listener_heartbeat()
    return True


def restart_message_intel_listeners(expected_owner: Any = None) -> bool:
    """Full stop/join/replace cycle for feed_stale watchdog and ops."""
    if not _retire_listener(expected_owner=expected_owner):
        return False
    with _lifecycle_lock:
        return _start_message_intel_listeners_locked()


def _reset_listener_if_dead() -> None:
    """Clear handle only after the worker thread has actually exited."""
    global _listener
    with _lifecycle_lock:
        if _watchdog_pass_fenced():
            return
        if _listener is None:
            return
        if _listener_thread_alive(_listener):
            return
        logger.warning("Telegram listener thread stopped — clearing stale handle")
        _listener = None
        _stop_heartbeat_loop()


def _listener_watchdog_interval_seconds() -> float:
    try:
        value = float(os.environ.get("MESSAGE_INTEL_LISTENER_WATCHDOG_SECONDS", "300"))
    except ValueError:
        return 300.0
    if not math.isfinite(value) or value <= 0:
        return 300.0
    return max(5.0, value)


def _watchdog_loop(stop: Any) -> None:
    global _watchdog_stop, _watchdog_thread
    _watchdog_tls.stop = stop
    try:
        while not stop.wait(_listener_watchdog_interval_seconds()):
            try:
                if not _listener_enabled():
                    continue
                if _listener_running_local() or _listener_alive_cross_process():
                    if _listener_running_local():
                        for step in (
                            _maybe_backfill_if_quiet,
                            _maybe_backfill_if_stale,
                            _maybe_restart_listener_if_feed_stale,
                        ):
                            if stop.is_set():
                                break
                            step()
                    continue
                if not _has_telegram_creds() or not _has_session_file():
                    continue
                if stop.is_set():
                    break
                logger.info("message-intel listener watchdog: restarting listener")
                _reset_listener_if_dead()
                start_message_intel_listeners()
            except Exception as exc:
                logger.warning("message-intel listener watchdog pass failed: %s", exc)
    finally:
        _watchdog_tls.stop = None
        me = threading.current_thread()
        with _loop_lock:
            if _watchdog_thread is me:
                _watchdog_thread = None
                _watchdog_stop = None
            if me in _retired_watchdog_threads:
                _retired_watchdog_threads.remove(me)


def _start_listener_watchdog() -> None:
    """Restart Telegram listener when its thread or cross-process heartbeat goes stale."""
    global _watchdog_stop, _watchdog_thread
    with _loop_lock:
        _retired_watchdog_threads[:] = [t for t in _retired_watchdog_threads if t.is_alive()]
        prior = _watchdog_thread
        if prior is not None and prior.is_alive():
            if _watchdog_stop is not None and not _watchdog_stop.is_set():
                return
            _retired_watchdog_threads.append(prior)
        stop = threading.Event()
        thread = threading.Thread(
            target=_watchdog_loop, args=(stop,), daemon=True, name="mi-listener-watchdog"
        )
        thread.start()
        _watchdog_stop = stop
        _watchdog_thread = thread


def _stop_listener_watchdog(join_timeout: float = 0.0) -> bool:
    """Stop the watchdog. True when no watchdog thread, retired ones included, is alive."""
    global _watchdog_stop, _watchdog_thread
    with _loop_lock:
        stop, thread = _watchdog_stop, _watchdog_thread
        if stop is not None:
            stop.set()
        _retired_watchdog_threads[:] = [t for t in _retired_watchdog_threads if t.is_alive()]
        pending = list(_retired_watchdog_threads)
    if thread is not None:
        pending.append(thread)
    if not _join_threads(pending, join_timeout):
        return False
    with _loop_lock:
        if thread is not None and _watchdog_thread is thread:
            _watchdog_thread = None
            _watchdog_stop = None
    return True


def _start_message_intel_listeners_locked() -> bool:
    """Create/start listener; caller must hold _lifecycle_lock (no blocking join)."""
    global _listener, _pending_start_backfill
    if _watchdog_pass_fenced():
        return False
    if not _listener_enabled():
        logger.info("Message-intel listeners disabled (MESSAGE_INTEL_LISTENER=off)")
        return False
    if _listener is not None and _listener_running_local():
        return True
    if _listener is not None:
        return False

    if not _has_telegram_creds():
        logger.info("Telegram listener skipped — TELEGRAM_API_ID/HASH not set")
        return False

    try:
        from message_intel.telegram_listener import TelegramListener
    except ImportError as exc:
        logger.warning("Telegram listener unavailable: %s", exc)
        return False

    from internal.message_intel.session import telegram_session_arg

    try:
        session = telegram_session_arg()
    except Exception as exc:
        logger.warning("Telegram listener skipped — session init failed: %s", exc)
        return False

    _listener = TelegramListener(
        on_message=_on_telegram_message,
        forward_to_ingest=False,
        session=session,
    )
    started = _listener.start()
    if started:
        _bump_listener_generation_unlocked()
        _touch_listener_heartbeat()
        _start_heartbeat_loop()
        _pending_start_backfill = True
        logger.info("Telegram message-intel listener started")
    else:
        _listener = None
    return started


def start_message_intel_listeners() -> bool:
    """Start configured social listeners (Telegram when creds present)."""
    global _listener
    old_to_join: Any = None
    with _lifecycle_lock:
        if _watchdog_pass_fenced():
            return False
        if not _listener_enabled():
            logger.info("Message-intel listeners disabled (MESSAGE_INTEL_LISTENER=off)")
            return False
        if _listener is not None:
            if _listener_thread_alive(_listener):
                if _listener_running_local():
                    return True
                old_to_join = _listener
                _stop_heartbeat_loop()
            else:
                _listener = None
                _stop_heartbeat_loop()

    if old_to_join is not None:
        if not _stop_and_join_listener(old_to_join):
            logger.warning(
                "message-intel listener start skipped: prior worker thread still shutting down"
            )
            return False
        with _lifecycle_lock:
            if _listener is old_to_join:
                _listener = None
                _clear_listener_heartbeat()

    with _lifecycle_lock:
        return _start_message_intel_listeners_locked()


# ponytail: heartbeat writes are fenced, so nothing recreates the file after the clear.
# Shutdown joins neither loop, so a backfill already inside trigger_backfill can finish after stop.
# Upgrade path: a bounded join of both loops before the clear, logged when one is still alive.
def stop_message_intel_listeners() -> None:
    global _pending_start_backfill
    _stop_listener_watchdog(join_timeout=0.0)
    with _lifecycle_lock:
        _pending_start_backfill = False
    _retire_listener(heartbeat_join_timeout=0.0)
