## Issue B: Stop public scenario-memory GETs writing data/scenario_memory.json (Refs #1652)
Model: composer-2.5 (slow). Review pair: Gemini (design; reviewed in the posted prompt) and GPT-4.6 Luna high (acceptance).
Unchanged from v5. Not re-read this pass except where noted.
Evidence:
- Backfill called from GETs: internal/learning/routes.py:1674 and scenario_outcome_stats (scenario_outcomes.py:284-286); saves via apply_stamps -> _save (scenario_outcomes.py:239-267; scenario_memory.py:235-255) [RE v5].
- The outcome-snapshot scheduler does not start in prod: background_boot.py:718 (if heavy), :721. Prod runs BACKGROUND_ON_WEB=off and WORKER_HEAVY=essential (fly.toml) [RE v5].
- Resolver cycle: _run_refresh_cycle (resolver_scheduler.py:1314), expire_stale (:1423), is_abandoned (:400), cycle_persist_guard (:574), generation (:609) [RE v5].
- record_outcome (scenario_memory.py:258-316) calls update_outcome and add_scenario, both `@_exclusive_writer` (:186, :134); the flock is per call on a fresh fd (:55-77). Decorating record_outcome over those deadlocks until the 5s timeout [RE by reading v5; timeout result GEM RAN].
Steps:
1. Backfill once per cycle inside _run_refresh_cycle, after expire_stale, in a non-fatal stage guarded by `not is_abandoned()`, the generation check, and `cycle_persist_guard()`.
2. Remove the backfill from scenario_outcome_stats (scenario_outcomes.py:284-286) and from GET /api/scenario-memory (internal/learning/routes.py:1674).
3. Locking: extract lock-free inner helpers; decorate only outer entry points with @_exclusive_writer, including record_outcome.
4. apply_stamps([]) returns before the lock, so no .lock is created [GEM].
5. _PendingIndex._record (scenario_outcomes.py:142-150) skips unchanged stamps [GEM].
6. scenario_outcome_stats: compute unresolvable_count before the [:50] slice, excluding rows awaiting backfill [GEM].
7. Doc touch: snapshot_guard.py:12-13 docstring (F5-4 note).
Acceptance:
- record_outcome succeeds without TimeoutError on both update and add paths.
- apply_stamps([]) creates no .lock.
- unresolvable_count is 0 for awaiting-backfill rows, and 60 (not 50) for 60 true orphans.
- A pending row is still stamped by a resolver cycle with the GET backfill removed.
- With the response cache reset, these GETs write nothing to data/scenario_memory.json: /api/scenario-memory, /api/learning/stats, /api/learning-metrics, /api/learning/health, /api/mindmap/state, /api/ops/readiness.
- Test: tests/test_scenario_memory_get_readonly.py. Patch scenario_memory._save and assert it is never called on those GETs; file bytes and response keys unchanged; exactly one _save per worker cycle with new outcomes. Add it to the "Endpoint contract + server + learning loop tests" step in .github/workflows/ci-smoke.yml (line not re-read).

