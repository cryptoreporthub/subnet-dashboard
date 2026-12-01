# FINAL drafts v6: #1652 split. Pin: 303a132e7fb5ba369a1710c42f972c0c6485ee45
Status: HELD. Nothing is filed, pushed, posted or sent. Local draft only. File only on the user's go.
Provenance tags: [RE] re-read at the pin with `git show 303a132:<path>` or `git grep -n <pat> 303a132`. [GEM] Gemini's claim (E review, comment 7302225974; earlier A/B review 7301009062). [NEW] proposed here. [PARENT] verified by the parent session, not re-run here. [INFERRED] reasoned from code, not run.
Change from v5: E is split into E and E-cache. Gemini's E review verdict was CHANGE FIRST (three BLOCKs E-01..E-03, two SHOULD-FIX, one NIT). Some claims and line numbers were spot-checked; see "Verified this pass".

## Decisions (draft; user to confirm E-03 split and small-item placement)
(a) E is split. E = "no learning-state writes from GETs", ships alone. E-cache = "no writes at all from GETs", a separate issue in the set.
(b) Near-miss hour shadows are KEPT. Port the two hour near-miss `shadow=True` recordings (server.py:2959-2974) into the worker hour job (`HourPickScheduler._tick`, internal/council/pick_scheduler.py:500-552) and lower the default `HOUR_PICK_REFRESH_MINUTES` from 180 to about 60 (pick_scheduler.py:31). Gemini E-02 BLOCK applies to this change.
(c) Smaller Gemini items are folded in. E-04 into E. E-05 part 1 (pick_scheduler.py:550) into E, part 2 (server.py:3454 `str(exc)`) into A's sanitize family. E-06 into D3.
(d) No `HOUR_PICK_REFRESH_MINUTES` override in fly.toml at 303a132: only `HOUR_PICK_CACHE_SECONDS = "60"` at fly.toml:80 [RE: `git show 303a132:fly.toml | grep -n HOUR_PICK` returned only line 80; `git grep HOUR_PICK_REFRESH_MINUTES 303a132` hits only pick_scheduler.py:31,459,588 and internal/liveness.py:112,116; PARENT verified the same]. Live Fly secrets and env are NOT verified.
Carried from v5 (unchanged, owner may veto):
- A: remove POST /api/scenario-memory (owner delegated; on merit).
- C: C1 and C2 merge before C. F5-4 is dropped from C.

## Verified this pass (at 303a132)
1. Do council_shadow readers pick up hour-horizon near-miss shadows? Readers exist and do not filter by horizon (grep-verified). That rows flow through them end to end is the worker's code reading, not run. See "Follow-up issue" below.
   - Producer: `record_pick_prediction(..., horizon_type="hour", shadow=True)` sets `pick_source = "council_shadow"` (prediction_loop.py:292), `shadow = True` (:303-304), `horizon_hours = 1` for hour (:250), and stores `horizon_type` (:273) [RE].
   - internal/accuracy_lift/populations.py:17-21 `is_shadow_row` keys on `shadow`/`counterfactual` or `pick_source == "council_shadow"`; :66-70 `pick_source_bucket` returns "council_shadow". `grep -n horizon` on populations.py and learning/evidence.py returns nothing: neither filters by horizon [RE].
   - internal/learning/evidence.py:27-52 `evidence_population` returns "council_shadow" when `row.get("shadow")`; `evidence_source` maps it to "shadow" [RE]. No horizon test.
   - Consumers: accuracy_lift/measure.py:353 (`by_pick_source`), :441 (`by_pick_source_30d` via `population_of`), :442 (`by_horizon_30d` labels by `horizon_type`, so hour shadows show as "hour") [RE]. Rows come from `load_predictions()` filtered only by window and resolved state (measure.py:395-405) [RE]. resolver.py:1283-1291 counts `shadow_gradable` from all resolved shadow rows regardless of horizon; :1560-1566 retires expired shadows [RE].
   - Boundary: shadows never nudge council weights (resolver.py:241-244 `_skip_council_learning`; populations.py `is_council_trust_row` excludes shadows) [RE]. That is by design. Dropping hour shadows would remove them from the shadow accuracy buckets, not from weights.
2. state_vector.py hydration claim: VERIFIED by reading, not by running.
   - Default `allow_hydration: bool = True` at :129 (`_get_price_history`) [RE]; `if not allow_hydration: return _empty_price_history()` at :154-155 [RE]; the hydrating path calls `_lazy_fill_price_candles` (:118-124) -> `fetch_ohlcv(..., use_cache=True)` [RE].
   - Hour scorer `score_subnet_for_hour`: `_compute_technical_indicators(sn)` at :1695 and `_get_price_history(sn.get("netuid"), sn)` at :1701, no flag, so hydration ON [RE].
   - Day scorer `score_subnet_for_day`: `allow_hydration=False` at :1826 and :1832 [RE], with the comment "Technical history is cache-only here".
   - Write sink: price_fetcher.py:126 opens `cache_path + ".lock"` (a write), :152 `os.replace` of the cache file, :450-453 `_save_json` under the lock [RE]. That a cold-cache GET actually writes data/price_cache.json is [GEM, RAN per Gemini]; I did not run it. Also not checked: the third call site at state_vector.py:2122-2126 (a function taking `allow_hydration` that passes it through).
3. GET / reaching the hour writes: NOT CONFIRMED, DIFFERS FROM GEMINI. Chain by name: `_ordered_hour_picks` <- `_pick_sections` (dashboard_context.py:370) <- `build_learning_dashboard_context` (:471, called at server.py:1612 inside `_build_index_context`) and `_shell_pump_and_picks(include_picks=True)` (server.py:1127-1131, called at :1500 inside `_degraded_index_context`) [RE]. `git grep` for `_build_index_context|_resolve_index_context|_degraded_index_context` finds only definitions and each other (server.py:869 `pool.submit(_build_index_context ...)`, :878/:885 degraded); the only home-page render path I found (server.py:846, :900) uses `_minimal_index_context` [RE by name]. No route handler references `_resolve_index_context`. So GET / may be dead for this path. Gemini says server.py:1131, 1500, 1612 make GET / a caller [GEM]. Treated as unconfirmed; E-cache keeps the item per the other session's note (user to confirm), and a live GET / instrumented run settles it.
4. E-04 test: `git grep _record_pick_in_learning_loop 303a132` finds only server.py:2721 (def), :2943 (the one call), tests/test_hourly_publish_gate.py:7 (import) and :118 (call) [RE]. So deleting the function breaks only that test.
5. E-05: pick_scheduler.py:502-503 `run_once` calls `_tick(reschedule=False)`; :550-551 is `if still_scheduled: schedule_in_seconds(...)` and never reads `reschedule` [RE]. server.py:3454 `return {"picks": [], "error": str(exc)}` [RE]. `public_error` lives in internal/api_errors.py:11 and is not imported in server.py at the pin (no hit for it in server.py) [RE]. Importing it is part of the fix.
6. Worker vs GET difference [RE]: `_tick` calls `select_hourly_pick` then `_record_hour_pick(pick, subnets, ctx)` for #1 only (pick_scheduler.py:525-526); no `score_universe`, no near-miss. `_record_hour_pick` (:182-226) handles HOLD via `record_hold_decision` and long via `record_pick_prediction` + `pick_history.record_hour_pick`. The GET (server.py:2943, 2948-2974) records #1 then near-miss #2 and #3 with `shadow=True`. On `select_hourly_pick` failure the GET falls back to `_highest_emission_pick` and records a HOLD (server.py:2899-2900); the worker records nothing (pick_scheduler.py:539-542).

## Overlaps with open issues
- #1653 (write-auth brute force): does not name scenario-memory [RE v5 body grep]. Separate issue.
- #1654 (resolver POSTs swallow exceptions): link to B only.
- #1655 (strict bucket): item 3 names POST /api/scenario-memory. A closes that item for this route; rest stays separate.
- No open issue covers F5 refresh removal, the refresher, or the deploy-guard retry. Not re-checked this pass.

