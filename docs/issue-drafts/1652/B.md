## Issue B: Stop public scenario-memory GETs writing data/scenario_memory.json (Refs #1652)
Model: composer-2.5 (slow). Review pair: Gemini (design; reviewed in the posted prompt) and GPT-4.6 Luna high (acceptance).
Line numbers re-checked at 303a132 in the cleanup pass: internal/learning/routes.py:1674; scenario_outcomes.py:239 (backfill def) and :284-286; scenario_memory.py:134, :186, :235, :258 (decorator or def lines; the defs are at :135, :187, :235, :258) and the writer def at :55 (its 55-77 range not re-checked); resolver_scheduler.py:400, :574, :609, :1314, :1423; background_boot.py:718, :721; snapshot_guard.py:12-13; ci-smoke.yml:63. Not re-checked: the _save line ranges and the new test file. Step 8 lines (scenario_outcomes.py:60-62, :118-140, :176, :221, :230, :255; memory_scoring.py:67; state_vector.py:1750, :1894; populations.py:17-21) re-read at 303a132 in the Gemini revision round; nothing was run.
Evidence:
- Backfill called from GETs: internal/learning/routes.py:1674 and scenario_outcome_stats (scenario_outcomes.py:284-286); saves via apply_stamps -> _save (scenario_outcomes.py:239 (backfill def); scenario_memory.py:235 (apply_stamps def)) [RE].
- The outcome-snapshot scheduler does not start in prod: background_boot.py:718 (if heavy), :721. Prod runs BACKGROUND_ON_WEB=off and WORKER_HEAVY=essential (fly.toml) [RE].
- Resolver cycle: _run_refresh_cycle (resolver_scheduler.py:1314), expire_stale (:1423), is_abandoned (:400), cycle_persist_guard (:574), generation (:609) [RE].
- record_outcome (scenario_memory.py:258-316) calls update_outcome and add_scenario, both `@_exclusive_writer` (:186, :134); the flock is per call on a fresh fd (:55-77). Decorating record_outcome over those deadlocks until the 5s timeout [RE by reading; timeout result GEM RAN].
Steps:
1. Backfill once per cycle inside _run_refresh_cycle, after expire_stale, in a non-fatal stage guarded by `not is_abandoned()`, the generation check, and `cycle_persist_guard()`.
2. Remove the backfill from scenario_outcome_stats (scenario_outcomes.py:284-286) and from GET /api/scenario-memory (internal/learning/routes.py:1674).
3. Locking: extract lock-free inner helpers; decorate only outer entry points with @_exclusive_writer, including record_outcome.
4. apply_stamps([]) returns before the lock, so no .lock is created [GEM].
5. _PendingIndex._record (scenario_outcomes.py:142-150) skips unchanged stamps [GEM].
6. scenario_outcome_stats: compute unresolvable_count before the [:50] slice, excluding rows awaiting backfill [GEM].
7. Doc touch: snapshot_guard.py:12-13 docstring (F5-4 note).
8. Shadow rows must not stamp scenario memory [GEM, VERIFIED at 303a132]. Mechanism [RE]: `_PendingIndex.stamp` (scenario_outcomes.py:118-140) matches a resolved prediction by `scenario_id`, then prediction id, then `(name, netuid)`, then `name` alone, with no shadow test. `scenario_outcome_adjustment` (memory_scoring.py:67) tilts real pick scores by up to 2 points from any scenario with a resolved outcome for the netuid, and both scorers call it (state_vector.py:1750, :1894). So a graded shadow row can stamp an outcome onto a real pick's scenario row and move later scores, which contradicts "shadows never nudge" (resolver.py:241-244). Fix: drop rows where `is_shadow_row` is true (internal/accuracy_lift/populations.py:17-21: `shadow`, `counterfactual`, or `pick_source == "council_shadow"`) from `_resolved_predictions()` (scenario_outcomes.py:60-62), whose only caller is the backfill list comprehension at :255. Keep the lock-free `_add_scenario_unlocked` / `_update_outcome_unlocked` helpers under `@_exclusive_writer` as in step 3.
   Placement differs from Gemini's wording (`_load_prediction_buckets`, :31-57). That function also feeds `list_unresolvable_scenarios` (:230) and `_scenario_awaiting_prediction` (:221), which need to see open shadow rows; filtering there would report legacy shadow-linked scenarios as unresolvable noise. Legacy scenario rows already linked to a shadow prediction stay pending after this change; `_classify_unresolvable` (:176) must not report them as `match_failed` (give them a distinct reason or skip them). New shadow rows stop creating scenario rows once E step 1 lands.
Acceptance:
- record_outcome succeeds without TimeoutError on both update and add paths.
- apply_stamps([]) creates no .lock.
- unresolvable_count is 0 for awaiting-backfill rows, and 60 (not 50) for 60 true orphans.
- A pending row is still stamped by a resolver cycle with the GET backfill removed.
- A resolved shadow prediction (`shadow`, `counterfactual`, or `pick_source == "council_shadow"`) stamps no scenario, including through the `(name, netuid)` and `name` fallbacks, and a pending scenario linked only to a shadow prediction is not reported as `match_failed`.
- With the response cache reset, these GETs write nothing to data/scenario_memory.json: /api/scenario-memory, /api/learning/stats, /api/learning-metrics, /api/learning/health, /api/mindmap/state, /api/ops/readiness.
- Test: tests/test_scenario_memory_get_readonly.py. Patch scenario_memory._save and assert it is never called on those GETs; file bytes and response keys unchanged; exactly one _save per worker cycle with new outcomes. Add it to the "Endpoint contract + server + learning loop tests" step in .github/workflows/ci-smoke.yml (step at line 63, re-checked).

