"""Background schedulers shared by server lifespan (combined) and internal.worker."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from typing import Callable, ContextManager, Optional

logger = logging.getLogger(__name__)

def _log_scheduler_start(name: str, result: object) -> None:
    """Log every scheduler start() result; WARNING when started=False (never swallow)."""
    if not isinstance(result, dict):
        logger.info("%s start result: %s", name, result)
        return
    not_started: list = []
    if result.get("started") is False:
        not_started.append(result)
    for key in ("daily", "hour"):
        nested = result.get(key)
        if isinstance(nested, dict) and nested.get("started") is False:
            not_started.append({key: nested})
    if not_started:
        logger.warning("%s start result (started=False): %s", name, result)
    else:
        logger.info("%s start result: %s", name, result)


BOOT_DEFER_SECONDS = int(os.environ.get("BOOT_DEFER_SECONDS", "45"))


def defer_boot(name: str, target: Callable[[], None], delay: Optional[int] = None) -> None:
    """ponytail: delay heavy boot threads so /health wins the first minute on Fly."""
    wait = BOOT_DEFER_SECONDS if delay is None else delay

    def _run() -> None:
        if wait > 0:
            time.sleep(wait)
        scope: ContextManager[None] = contextlib.nullcontext()
        try:
            from internal.process_memory import heavy_job_rss_scope, log_heavy_job_rss

            log_heavy_job_rss(f"boot_scheduler_started:{name}", "milestone")
            scope = heavy_job_rss_scope(f"boot_target:{name}")
        except Exception:
            pass
        try:
            with scope:
                target()
        except Exception as exc:
            logger.warning("%s boot task failed: %s", name, exc)

    threading.Thread(target=_run, daemon=True, name=name).start()


def _pump_boot_immediate() -> bool:
    raw = os.environ.get("PUMP_LADDER_BOOT_IMMEDIATE")
    if raw is not None and str(raw).strip() != "":
        return raw.strip().lower() in ("1", "true", "yes", "on")
    from internal.run_mode import is_worker_mode

    return is_worker_mode()


def _pump_inline_defer_seconds() -> int:
    try:
        return max(60, int(os.environ.get("PUMP_LADDER_INLINE_DEFER_SECONDS", "300")))
    except ValueError:
        return 300


def _pump_inline_scheduler_enabled() -> bool:
    flag = os.environ.get("PUMP_LADDER_INLINE_SCHEDULER", "off").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _price_cache_refresh_boot_immediate() -> bool:
    flag = os.environ.get("PRICE_CACHE_REFRESH_BOOT_IMMEDIATE", "off").strip().lower()
    return flag in ("1", "true", "yes", "on")


def _warm_subnet_name_cache() -> None:
    try:
        from internal.subnet_names import _tmc_display_names

        _tmc_display_names()
        logger.info("subnet name cache warmed (TMC)")
    except Exception as exc:
        logger.debug("subnet name cache warm skipped: %s", exc)


def _start_pump_ladder() -> None:
    from internal.run_mode import inline_worker_expected

    if inline_worker_expected() and not _pump_inline_scheduler_enabled():
        logger.info(
            "pump ladder scheduler skipped on inline worker (PUMP_LADDER_INLINE_SCHEDULER=off)"
        )
        return

    def _run() -> None:
        from internal.pump.scheduler import ensure_pump_ladder_scheduler

        result = ensure_pump_ladder_scheduler(immediate=_pump_boot_immediate())
        _log_scheduler_start("pump_ladder", result)

    from internal.run_mode import inline_worker_expected, is_worker_mode

    # ponytail: on split VM, defer pump scan until HTTP has been stable ~5 min — 120s
    # wedge was killing the only Fly machine (0-byte /health timeouts).
    delay = BOOT_DEFER_SECONDS
    if inline_worker_expected():
        delay = _pump_inline_defer_seconds()
    elif is_worker_mode():
        try:
            delay = max(15, int(os.environ.get("PUMP_LADDER_WORKER_BOOT_DEFER_SECONDS", "15")))
        except ValueError:
            delay = 15
    defer_boot("pump-ladder-scheduler", _run, delay=delay)


def _start_resolver() -> None:
    def _run() -> None:
        from internal.council.resolver_scheduler import start_prediction_resolver_scheduler
        from internal.run_mode import is_worker_mode

        default_immediate = "on" if is_worker_mode() else "off"
        immediate = os.environ.get("RESOLVER_BOOT_IMMEDIATE", default_immediate).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_prediction_resolver_scheduler(immediate=immediate)
        _log_scheduler_start("prediction_resolver", result)
        try:
            from internal.council.resolver_scheduler import (
                maybe_status_aware_resolver_revive_on_boot,
            )

            revive_out = maybe_status_aware_resolver_revive_on_boot()
            logger.info(
                "prediction_resolver status-aware boot revive: %s", revive_out
            )
        except Exception as exc:
            logger.warning(
                "prediction_resolver status-aware boot revive failed: %s", exc
            )

        def _recover() -> None:
            try:
                from internal.learning.ledger_heal import heal_daily_pick_ledger, reconcile_epoch_archives

                try:
                    archive_summary = reconcile_epoch_archives()
                    if not archive_summary.get("ok"):
                        logger.warning("epoch archive reconciliation failed: %s", archive_summary)
                except Exception as exc:
                    logger.warning("epoch archive reconciliation raised: %s", exc)
                summary = heal_daily_pick_ledger(dry_run=False)
                logger.info("daily pick ledger heal on boot: %s", summary)
            except Exception as exc:
                logger.warning("daily pick ledger heal boot failed: %s", exc)

            try:
                from internal.learning.pump_lead_recover import recover_overdue_pump_leads

                summary = recover_overdue_pump_leads(dry_run=False)
                if summary.get("ok") is True:
                    logger.info("pump_lead recover on boot: %s", summary)
                else:
                    logger.warning("pump_lead recover on boot failed: %s", summary)
            except Exception as exc:
                logger.warning("pump_lead recover boot failed: %s", exc)

            try:
                from internal.learning.ledger_heal import run_rebalance_unless_blocked
                from internal.council.weights import maybe_rebalance_council_weights_on_boot

                summary = run_rebalance_unless_blocked(maybe_rebalance_council_weights_on_boot).result
                if summary and summary.get("skipped"):
                    logger.info("council weight rebalance on worker boot skipped: %s", summary["skipped"])
                elif summary:
                    logger.info(
                        "council weight rebalance on worker boot: archive_used=%s rows=%s after=%s",
                        summary.get("archive_used"),
                        summary.get("rows_replayed"),
                        summary.get("after"),
                    )
            except Exception as exc:
                logger.warning("council weight rebalance boot failed: %s", exc)

        threading.Thread(target=_recover, daemon=True, name="pump-lead-recover").start()

    # The scheduler start itself is cheap and must publish running state early
    # on the dedicated worker. ``immediate`` only controls the first resolver
    # tick; deferring the whole scheduler leaves readiness false during boot.
    from internal.run_mode import is_worker_mode

    delay = 0 if is_worker_mode() else max(BOOT_DEFER_SECONDS + 10, 15)
    defer_boot("prediction-resolver", _run, delay=delay)


def _start_scenario_outcomes_backfill() -> None:
    def _run() -> None:
        from internal.learning.scenario_outcomes import (
            backfill_interval_seconds,
            start_scenario_outcomes_backfill_scheduler,
        )

        start_scenario_outcomes_backfill_scheduler(start_delay_seconds=0)
        logger.info(
            "scenario outcomes backfill scheduler every %ss",
            backfill_interval_seconds(),
        )

    defer_boot("scenario-outcomes-backfill", _run, delay=max(BOOT_DEFER_SECONDS, 5))


def _start_whale_warm_scheduler() -> None:
    def _tick() -> None:
        import contextlib

        scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
        try:
            from internal.process_memory import heavy_job_rss_scope

            scope = heavy_job_rss_scope("whale_ledger_warm")
        except ImportError:
            pass
        with scope:
            try:
                from internal.pump.taostats_overlay import active_ladder_netuids
                from internal.whales.warm import ensure_whale_ledger_warm

                candidates = list(active_ladder_netuids())
                if not candidates:
                    candidates = [64, 6, 2, 3, 7, 10, 18, 52, 97, 1]
                ensure_whale_ledger_warm(candidates)
            except Exception as exc:
                logger.warning("whale warm tick failed: %s", exc)

    try:
        minutes = int(os.environ.get("WHALE_LEDGER_WARM_INTERVAL_MINUTES", "20"))
    except ValueError:
        minutes = 20
    minutes = max(5, min(minutes, 120))

    def _run() -> None:
        from internal.job_scheduler import schedule_interval_seconds

        schedule_interval_seconds(
            "whale-ledger-warm",
            _tick,
            minutes * 60,
            start_delay_seconds=max(BOOT_DEFER_SECONDS + 30, 60),
        )
        logger.info("whale ledger warm scheduler every %s min", minutes)

    defer_boot("whale-warm-scheduler", _run, delay=max(BOOT_DEFER_SECONDS, 5))


def _start_tmp_reaper_scheduler() -> None:
    from internal.run_mode import is_worker_mode

    if not is_worker_mode():
        return

    def _tick() -> None:
        import contextlib

        scope: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
        try:
            from internal.process_memory import heavy_job_rss_scope

            scope = heavy_job_rss_scope("tmp_boot_reaper")
        except ImportError:
            pass
        with scope:
            from internal.tmp_boot_reaper import maybe_reap_scheduled

            maybe_reap_scheduled()

    def _run() -> None:
        from internal.job_scheduler import schedule_interval_seconds

        schedule_interval_seconds(
            "tmp-boot-reaper",
            _tick,
            3600,
            start_delay_seconds=max(BOOT_DEFER_SECONDS + 30, 60),
        )
        logger.info("tmp boot reaper scheduled every 3600s (worker)")

    defer_boot("tmp-reaper-hourly", _run, delay=max(BOOT_DEFER_SECONDS, 5))


def _start_pick_schedulers() -> None:
    """Phase 1 — traffic-independent daily + hour pick creation (essential)."""

    def _run() -> None:
        from internal.council.pick_scheduler import start_pick_schedulers

        immediate = os.environ.get("PICK_SCHEDULER_BOOT_IMMEDIATE", "off").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_pick_schedulers(immediate=immediate)
        _log_scheduler_start("daily_hour_pick", result)

    # After resolver (+10); avoid coinciding with pump first scan.
    defer_boot("pick-schedulers", _run, delay=max(BOOT_DEFER_SECONDS + 20, 60))


def _warm_judges_cache() -> None:
    """Fill /api/judges cache off the request path so hydrate sees less naked busy."""

    def _run() -> None:
        try:
            from internal.judges.council_routes import warm_judges_cache

            warm_judges_cache()
            logger.info("judges cache warm kicked")
        except Exception as exc:
            logger.warning("judges cache warm failed: %s", exc)

    defer_boot("judges-cache-warm", _run, delay=max(BOOT_DEFER_SECONDS + 25, 70))


def _message_intel_enabled() -> bool:
    flag = os.environ.get("MESSAGE_INTEL_LISTENER", "auto").strip().lower()
    return flag not in ("off", "false", "0", "no")


def _message_intel_outcomes_enabled() -> bool:
    """Outcome grading runs even when Telegram listener is off (grades existing rows)."""
    flag = os.environ.get("MESSAGE_INTEL_OUTCOMES", "on").strip().lower()
    return flag not in ("off", "false", "0", "no")


def _maybe_start_message_intel() -> None:
    """Telegram ingest starts promptly on a dedicated worker, deferred on web."""

    def _outcomes() -> None:
        from internal.message_intel.outcome_loop import start_price_outcome_loop

        start_price_outcome_loop()

    outcome_delay = int(
        os.environ.get("MESSAGE_INTEL_OUTCOME_DEFER_SECONDS", str(max(BOOT_DEFER_SECONDS + 30, 90)))
    )
    if _message_intel_outcomes_enabled():
        defer_boot("message-intel-outcomes", _outcomes, delay=outcome_delay)

    if not _message_intel_enabled():
        return

    def _listeners() -> None:
        from internal.message_intel.listener_service import (
            _start_listener_watchdog,
            start_message_intel_listeners,
        )

        _start_listener_watchdog()
        start_message_intel_listeners()

    # Keep web deferral: full heavy mode wedged prod with live subnets + Telegram.
    from internal.run_mode import is_worker_mode

    listener_delay = int(
        os.environ.get(
            "MESSAGE_INTEL_LISTENER_DEFER_SECONDS",
            "0" if is_worker_mode() else str(max(BOOT_DEFER_SECONDS + 60, 120)),
        )
    )
    defer_boot("message-intel-listeners", _listeners, delay=listener_delay)


def _summary_bot_defer_seconds() -> int:
    from internal.run_mode import is_worker_mode

    if is_worker_mode():
        raw = os.environ.get("TELEGRAM_SUMMARY_BOT_DEFER_SECONDS", "15")
        try:
            return max(0, int(raw))
        except ValueError:
            return 15
    return max(BOOT_DEFER_SECONDS + 15, 60)


def _maybe_start_summary_bot() -> None:
    """SS-TG W6 — Bot API /summary (independent of Telethon MESSAGE_INTEL_LISTENER)."""
    from internal.run_mode import is_worker_mode

    if not is_worker_mode():
        logger.info("Telegram summary bot skipped — worker-only (RUN_MODE=worker)")
        return

    from internal.message_intel.summary_bot import summary_bot_enabled, start_summary_bot

    if not summary_bot_enabled():
        return
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        return

    def _run() -> None:
        start_summary_bot()

    defer_boot("telegram-summary-bot", _run, delay=_summary_bot_defer_seconds())


def schedule_summary_bot_worker_watchdog() -> None:
    """Log/retry if worker boot completes without a live summary-bot poll loop."""
    from internal.run_mode import is_worker_mode

    if not is_worker_mode():
        return

    def _run() -> None:
        time.sleep(120)
        from internal.message_intel.summary_bot import (
            summary_bot_enabled,
            summary_bot_running,
            start_summary_bot,
        )

        if not summary_bot_enabled():
            return
        if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
            return
        if summary_bot_running():
            return
        logger.warning(
            "Telegram summary bot not polling 120s after worker boot; retrying start_summary_bot()"
        )
        start_summary_bot()
        if not summary_bot_running():
            logger.warning(
                "Telegram summary bot still not polling after watchdog retry "
                "(check TELEGRAM_BOT_TOKEN, 409 conflict, or getUpdates errors in logs)"
            )

    threading.Thread(target=_run, daemon=True, name="telegram-summary-bot-watchdog").start()


def _maybe_start_trend_alert() -> None:
    """Trending #1 takeover push alert (SS-TG follow-on; independent of /summary commands)."""
    from internal.message_intel.trend_alert import trend_alert_enabled

    if not trend_alert_enabled():
        return
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        return

    def _run() -> None:
        from internal.message_intel.trend_alert import start_trend_alert_watcher

        start_trend_alert_watcher()

    defer_boot("trend-takeover-alert", _run, delay=max(BOOT_DEFER_SECONDS + 20, 90))


def _maybe_start_stake_alert() -> None:
    """Validator stake threshold push (SS-TG follow-on; direct-chain diff)."""
    from internal.message_intel.stake_alert import stake_alert_enabled

    if not stake_alert_enabled():
        return
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        return

    def _run() -> None:
        from internal.message_intel.stake_alert import start_stake_alert_watcher

        start_stake_alert_watcher()

    defer_boot("validator-stake-alert", _run, delay=max(BOOT_DEFER_SECONDS + 25, 95))


def _maybe_start_gainers_alert() -> None:
    """Daily top-5 gainers push (same list as /gainers, on a schedule)."""
    from internal.message_intel.gainers_alert import gainers_alert_enabled

    if not gainers_alert_enabled():
        return
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        return

    def _run() -> None:
        from internal.message_intel.gainers_alert import start_gainers_alert_watcher

        start_gainers_alert_watcher()

    defer_boot("gainers-alert", _run, delay=max(BOOT_DEFER_SECONDS + 30, 105))


def _start_price_cache_refresher() -> None:
    """Issue #1765 PR1 — paced OHLCV cache sweeps on the inline worker only."""

    def _run() -> None:
        from internal.indicators.price_cache_refresher import start_price_cache_refresher

        immediate = _price_cache_refresh_boot_immediate()
        result = start_price_cache_refresher(immediate=immediate)
        _log_scheduler_start("price_cache_refresher", result)

    from internal.indicators.price_cache_refresher import PRICE_CACHE_REFRESH_BOOT_DEFER_SECONDS

    defer_boot(
        "price-cache-refresher",
        _run,
        delay=max(BOOT_DEFER_SECONDS + 60, PRICE_CACHE_REFRESH_BOOT_DEFER_SECONDS),
    )


def _start_score_snapshot_scheduler() -> None:
    """Phase 2 — full-universe scores off the hot path (essential / worker)."""

    def _run() -> None:
        from internal.council.score_snapshots import start_score_snapshot_scheduler
        from internal.run_mode import is_worker_mode

        default_immediate = "on" if is_worker_mode() else "off"
        immediate = os.environ.get("SCORE_SNAPSHOT_BOOT_IMMEDIATE", default_immediate).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_score_snapshot_scheduler(immediate=immediate)
        _log_scheduler_start("score_snapshot", result)

    # After pick schedulers; full score is heavier.
    defer_boot("score-snapshots", _run, delay=max(BOOT_DEFER_SECONDS + 45, 90))


def _start_pick_audit_scheduler() -> None:
    """Nightly selection oracle replay (evidence loop — Python only)."""

    def _run() -> None:
        from internal.council.pick_audit_scheduler import start_pick_audit_scheduler

        immediate = os.environ.get("PICK_AUDIT_BOOT_IMMEDIATE", "off").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_pick_audit_scheduler(immediate=immediate)
        _log_scheduler_start("pick_selection_audit", result)

    defer_boot("pick-audit-scheduler", _run, delay=max(BOOT_DEFER_SECONDS + 50, 95))


def _start_chain_price_forward_recorder() -> None:
    def _run() -> None:
        from internal.chain_price import start_forward_recorder

        result = start_forward_recorder()
        _log_scheduler_start("chain_price_forward", result)

    defer_boot("chain-price-forward-recorder", _run, delay=max(BOOT_DEFER_SECONDS + 40, 90))


def _start_pump_desk_snapshot_scheduler() -> None:
    """Periodic pump desk + learning health snapshot (replaces Ditto 15m fetch)."""

    def _run() -> None:
        from internal.pump.desk_snapshot_scheduler import start_pump_desk_snapshot_scheduler

        immediate = os.environ.get("PUMP_DESK_SNAPSHOT_BOOT_IMMEDIATE", "off").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_pump_desk_snapshot_scheduler(immediate=immediate)
        _log_scheduler_start("pump_desk_snapshot", result)

    defer_boot("pump-desk-snapshot", _run, delay=max(BOOT_DEFER_SECONDS + 55, 100))


def _start_outcome_snapshot_scheduler() -> None:
    """Learning outcome + council health artifact (Ditto Health Monitor feed)."""

    def _run() -> None:
        from internal.learning.outcome_snapshot_scheduler import start_outcome_snapshot_scheduler

        immediate = os.environ.get("OUTCOME_SNAPSHOT_BOOT_IMMEDIATE", "on").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_outcome_snapshot_scheduler(immediate=immediate)
        _log_scheduler_start("learning_outcome_snapshot", result)

    defer_boot("outcome-snapshot", _run, delay=max(BOOT_DEFER_SECONDS + 30, 75))


def _start_calibration_snapshot_scheduler() -> None:
    """Daily Telegram calibration health snapshot — warns on factor drift."""

    def _run() -> None:
        from internal.message_intel.calibration_snapshot_scheduler import (
            start_calibration_snapshot_scheduler,
        )

        immediate = os.environ.get("CALIBRATION_SNAPSHOT_BOOT_IMMEDIATE", "off").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_calibration_snapshot_scheduler(immediate=immediate)
        _log_scheduler_start("calibration_snapshot", result)

    defer_boot("calibration-snapshot", _run, delay=max(BOOT_DEFER_SECONDS + 35, 80))


def _start_dev_radar_github_scheduler() -> None:
    """Dev Pulse v2 — GitHub velocity cache on worker volume."""

    def _run() -> None:
        from internal.dev_radar.github_sync import start_dev_radar_github_scheduler
        from internal.run_mode import is_worker_mode

        if not is_worker_mode():
            logger.info("dev radar github sync skipped (not worker mode)")
            return
        immediate = os.environ.get("DEV_RADAR_GITHUB_BOOT_IMMEDIATE", "off").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        result = start_dev_radar_github_scheduler(immediate=immediate)
        _log_scheduler_start("dev_radar_github", result)

    defer_boot("dev-radar-github", _run, delay=max(BOOT_DEFER_SECONDS + 60, 120))


def start_background_workers(*, heavy: Optional[bool] = None) -> None:
    """Start background schedulers.

    * **essential** (default on web with ``BACKGROUND_ON_WEB=essential``): pump
      ladder, resolver, whale warm, registry freshness, and (when enabled)
      deferred Telegram message-intel — no live-subnet wedge.
    * **heavy** (worker or ``BACKGROUND_ON_WEB=on``): also live subnets and feed
      warmup on top of essential.
    """
    from internal.run_mode import stage2_hop_mode

    if stage2_hop_mode():
        logger.info("Stage 2 hop worker — background schedulers skipped (flycast proof only)")
        return

    try:
        from internal.tmp_boot_reaper import maybe_reap_at_boot

        maybe_reap_at_boot()
    except Exception as exc:
        logger.debug("tmp boot reaper skipped: %s", exc)

    from internal.run_mode import (
        background_heavy_on_web,
        is_worker_mode,
        live_subnets_sync_owner_enabled,
        score_snapshot_producer_enabled,
        worker_heavy_feeds_enabled,
    )

    if is_worker_mode():
        try:
            from internal.council.price_reference import run_startup_cache_coverage_audit

            run_startup_cache_coverage_audit()
        except Exception as exc:
            logger.error("startup cache coverage audit failed: %s", exc)
            raise
    else:

        def _cache_coverage_audit() -> None:
            from internal.council.price_reference import run_startup_cache_coverage_audit

            run_startup_cache_coverage_audit()

        defer_boot("cache-coverage-audit", _cache_coverage_audit, delay=0)

    if heavy is None:
        heavy = worker_heavy_feeds_enabled() if is_worker_mode() else background_heavy_on_web()

    from internal.run_mode import is_worker_mode

    defer_boot("subnet-name-cache", _warm_subnet_name_cache, delay=0)

    try:
        if is_worker_mode():
            from internal.subnet_universe import ensure_background_refresh

            defer_boot("subnet-universe-refresh", ensure_background_refresh, delay=0)
            logger.info("subnet universe background refresh scheduled (worker writer)")
        else:
            from internal.subnet_universe import ensure_universe_reader

            defer_boot("subnet-universe-reload", ensure_universe_reader, delay=0)
            logger.info("subnet universe disk reload scheduled (web reader)")
    except Exception as exc:
        logger.warning("subnet universe refresh failed to start: %s", exc)

    try:
        from internal.freshness import start_background_sync

        boot_sync = os.environ.get("BOOT_BACKGROUND_SYNC_IMMEDIATE", "off").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        scope: ContextManager[None] = contextlib.nullcontext()
        try:
            from internal.process_memory import heavy_job_rss_scope, log_heavy_job_rss

            log_heavy_job_rss("boot_scheduler_started:registry_freshness_sync", "milestone")
            scope = heavy_job_rss_scope("boot_target:registry_freshness_sync")
        except ImportError:  # RSS bookends are observability; never fail the sync start
            pass
        with scope:
            start_background_sync(immediate=boot_sync)
        logger.info("Registry freshness background sync started")
    except Exception as exc:
        logger.warning("Registry freshness sync failed to start: %s", exc)

    _start_pump_ladder()
    _start_resolver()
    _start_scenario_outcomes_backfill()
    _start_whale_warm_scheduler()
    _start_tmp_reaper_scheduler()
    _start_pick_schedulers()
    _maybe_start_message_intel()
    _maybe_start_summary_bot()
    _maybe_start_trend_alert()
    _maybe_start_stake_alert()
    _maybe_start_gainers_alert()

    # Pump-desk snapshots are an essential worker-owned artifact, not a
    # live-subnet/heavy feed. Keep combined web mode behavior unchanged while
    # ensuring the essential worker registers the producer too.
    if is_worker_mode() or heavy:
        _start_pump_desk_snapshot_scheduler()

    if score_snapshot_producer_enabled():
        _start_score_snapshot_scheduler()

    if is_worker_mode():
        _start_price_cache_refresher()
        try:
            from internal.chain_price.config import forward_record_enabled

            if forward_record_enabled():
                _start_chain_price_forward_recorder()
        except Exception as exc:
            logger.warning("chain price forward recorder failed to start: %s", exc)

    # Optional full-universe jobs stay off the essential worker. They can hold
    # the GIL for long periods and compete with the worker's HTTP health port.
    if heavy:
        _warm_judges_cache()
        _start_pick_audit_scheduler()
        _start_outcome_snapshot_scheduler()
        _start_calibration_snapshot_scheduler()
        _start_dev_radar_github_scheduler()

    if live_subnets_sync_owner_enabled():
        try:
            from internal.live_subnets import bootstrap_live_subnets_cache, start_live_subnets_sync

            def _live_subnets_boot() -> None:
                from internal.live_subnets import _record_boot_status, registry_ready

                _record_boot_status(phase="boot_start")
                if not registry_ready():
                    _record_boot_status(
                        phase="deferred",
                        ok=False,
                        reason="registry_not_ready",
                    )
                    logger.info("Live subnets sync deferred until registry refresh")
                    defer_boot(
                        "live-subnets-registry-retry",
                        _live_subnets_boot,
                        delay=max(30, int(os.environ.get("LIVE_SUBNETS_REGISTRY_RETRY_SECONDS", "60"))),
                    )
                    return
                bootstrap_live_subnets_cache()
                start_live_subnets_sync()
                _record_boot_status(phase="boot_done")

            boot_delay = max(BOOT_DEFER_SECONDS, 5)
            defer_boot("live-subnets-boot", _live_subnets_boot, delay=boot_delay)
            logger.info(
                "Live subnets sync scheduled (deferred %ss, worker=%s, owner=%s)",
                boot_delay,
                is_worker_mode(),
                live_subnets_sync_owner_enabled(),
            )
        except Exception as exc:
            logger.warning("Live subnets sync failed to start: %s", exc)

    if not heavy:
        if is_worker_mode() and not heavy:
            logger.info("background workers: essential mode (heavy feeds skipped)")
        return

    try:
        from internal.subnets.feed import warm_subnet_feed

        defer_boot("subnet-feed-warmup", warm_subnet_feed)
        logger.info("Subnet feed warmup deferred %ss", BOOT_DEFER_SECONDS)
    except Exception as exc:
        logger.warning("Subnet feed warmup failed to start: %s", exc)


def stop_background_workers() -> None:
    try:
        from internal.message_intel.summary_bot import stop_summary_bot

        stop_summary_bot()
    except Exception:
        pass
    try:
        from internal.message_intel.trend_alert import stop_trend_alert_watcher

        stop_trend_alert_watcher()
    except Exception:
        pass
    try:
        from internal.message_intel.stake_alert import stop_stake_alert_watcher

        stop_stake_alert_watcher()
    except Exception:
        pass
    try:
        from internal.message_intel.gainers_alert import stop_gainers_alert_watcher

        stop_gainers_alert_watcher()
    except Exception:
        pass
    try:
        from internal.message_intel.listener_service import stop_message_intel_listeners

        stop_message_intel_listeners()
    except Exception:
        pass
    try:
        from internal.message_intel.outcome_loop import stop_price_outcome_loop

        stop_price_outcome_loop()
    except Exception:
        pass
    try:
        from internal.council.resolver_scheduler import stop_prediction_resolver_scheduler

        stop_prediction_resolver_scheduler()
    except Exception:
        pass
    try:
        from internal.pump.scheduler import stop_pump_ladder_scheduler

        stop_pump_ladder_scheduler()
    except Exception:
        pass
    try:
        from internal.council.pick_scheduler import stop_pick_schedulers

        stop_pick_schedulers()
    except Exception:
        pass
    try:
        from internal.council.pick_audit_scheduler import stop_pick_audit_scheduler

        stop_pick_audit_scheduler()
    except Exception:
        pass
    try:
        from internal.pump.desk_snapshot_scheduler import stop_pump_desk_snapshot_scheduler

        stop_pump_desk_snapshot_scheduler()
    except Exception:
        pass
    try:
        from internal.chain_price import stop_forward_recorder

        stop_forward_recorder()
    except Exception:
        pass
    try:
        from internal.learning.outcome_snapshot_scheduler import stop_outcome_snapshot_scheduler

        stop_outcome_snapshot_scheduler()
    except Exception:
        pass
    try:
        from internal.message_intel.calibration_snapshot_scheduler import (
            stop_calibration_snapshot_scheduler,
        )

        stop_calibration_snapshot_scheduler()
    except Exception:
        pass
    try:
        from internal.council.score_snapshots import stop_score_snapshot_scheduler

        stop_score_snapshot_scheduler()
    except Exception:
        pass
    try:
        from internal.learning.scenario_outcomes import stop_scenario_outcomes_backfill_scheduler

        stop_scenario_outcomes_backfill_scheduler()
    except Exception:
        pass
    try:
        from internal.job_scheduler import cancel_job, shutdown_background_scheduler

        cancel_job("whale-ledger-warm")
        shutdown_background_scheduler()
    except Exception:
        pass
