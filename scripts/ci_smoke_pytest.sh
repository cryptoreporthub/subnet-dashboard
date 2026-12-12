#!/usr/bin/env bash
# CI smoke pytest module list — single source of truth (do not inline this list in ci-smoke.yml).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export DISABLE_BACKGROUND_SCANS="${DISABLE_BACKGROUND_SCANS:-1}"
set -o pipefail
python -m pytest tests/test_ci_smoke_workflow.py tests/test_endpoint_contract.py tests/test_f04_persistence.py tests/test_server.py \
  tests/test_learning_loop_health.py \
  tests/test_learning_metrics_cold_fallback.py \
  tests/test_scenario_memory_get_readonly.py \
  tests/test_scenario_backfill_tick_and_precedence.py \
  tests/test_scenario_ownership_invariants.py \
  tests/test_prediction_loop_closure.py \
  tests/test_learning_loop_impact.py \
  tests/test_audit_remediation.py \
  tests/test_resolver_web_guard.py \
  tests/test_phase_f_sqlite_store.py \
  tests/test_council_side_effect_honesty.py \
  tests/test_dpick_latency_logging.py \
  tests/test_dpick_parallel_fetch.py \
  tests/test_tmc_singleflight.py \
  tests/test_liveness_tracker.py \
  tests/test_soul_map_io.py \
  tests/test_no_handrolled_liveness.py \
  tests/test_resolver_scheduler.py \
  tests/test_pump_ladder_scheduler.py \
  tests/test_scheduler_contract.py \
  tests/test_indicators.py \
  tests/test_indicators_routes.py \
  tests/test_issue_1639_oscillators.py \
  tests/test_subnet_grouping_degraded.py \
  tests/test_honest_depth_s4.py \
  tests/test_root_context_b.py \
  tests/test_call_reasons_signal_impact.py \
  tests/test_check_score_snapshot_seed.py \
  tests/test_committed_seed.py \
  tests/test_scorer_identity.py \
  tests/test_scheduler_removal.py \
  tests/test_activity_receipts.py \
  tests/test_cockpit_picks_state.py \
  tests/test_cockpit_sections_issue_1663.py \
  tests/test_cockpit_sections_issue_1665.py \
  tests/test_issue_1670.py \
  tests/test_issue_1674_headers.py \
  tests/test_top_picks_snapshot_read.py \
  tests/test_dpick_shortlist.py \
  tests/test_build_cost.py \
  tests/test_build_receipt.py \
  tests/test_pick_scheduler.py \
  tests/test_subnet_universe.py \
  tests/test_universe_stale_stamp.py \
  tests/test_owner_guard.py \
  tests/test_rate_limit.py \
  tests/test_worker_volume_proxy.py \
  tests/test_shield_bot.py \
  tests/test_web_uvicorn_config.py \
  tests/test_rate_limit_uvicorn_xff.py \
  tests/test_deploy_blockers_resilience.py \
  tests/test_issue_1637_panel_postmortem.py \
  tests/test_mindmap_state_cache.py \
  tests/test_api_errors.py \
  tests/test_raw_errors_issue_1.py -q 2>&1 | tee ci-test-output.txt
exit "${PIPESTATUS[0]}"
