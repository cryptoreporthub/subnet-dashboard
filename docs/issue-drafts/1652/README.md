# Drafts: #1652 split. Pin: 303a132e7fb5ba369a1710c42f972c0c6485ee45
Status: HELD, round 3 applied. Draft PR #1662 (branch claude/issue-drafts-1652-clean; replaces closed #1661). Nothing is filed. The set-review prompt is posted on draft PR #1662 (comment 7303410921); the confirm-pass review on bfeaff87 is comment 7307342989. File only on the user's go.

## Draft index
- A, C1, C2, C, D: unchanged this round.
- B: scenario-memory GET writes; round 2 adds retirement of legacy shadow-linked rows (step 9), the `_classify_unresolvable` shadow check (step 10) and both hijack regression tests.
- E1 (new, replaces E): stop GET-path writes and fix every shadow side effect. Refs #1652. Ship E1 first, E2 right after.
- E2 (new): near-miss shadows in the worker, safe shared `_PICK_CACHE`, 90s tick timeout, scenario pre-load, dedupe key, cadence 90. Depends on E1.
- E-cache: no price-cache, DB-init or cache-fallback writes from other GET routes. Ships after E2 (needs its cache lock, key and pure helper). Carve-outs: subnets.db cold-boot fallback, desearch_spend.json telemetry; signals.json is G.
- site-fixes (new): cockpit rotation 24h key and raw exception text in all 13 cockpit panel sites.
- F (new, round 3): read-only daily-pick lookups on GET routes (pick-explain, /subnet/{netuid}, letter brain). Refs #1652.
- G (new, round 3): GET /api/signals read-only, signal generation moved to the worker. Refs #1652 as related, separate scope.
- Filing order: site-fixes, A, B, C1, C2, C, D, E1, E2, E-cache, F, G. #1652 closes by hand after A, B, C, E1 and F land. E1, E2, E-cache, B, site-fixes, F and G say "Refs #1652" and none says "Closes". A, C, C1, C2, D and GEMINI_REVIEW_PROMPT carry no closing wording and were not edited in round 3. Draft files carry placeholder Model lines; real Model lines and issue numbers are added at filing.
- Round 3: E1 re-arm change reverted (the `run_once()` re-arm stays), E1 reuses `run_judges` and `is_shadow_row`; E2 key rounding, timeout atomicity note, backoff arithmetic, end-to-end fixture detail; B step 9 commits to prune; E-cache ordering and carve-outs.
- OPEN_ITEMS: decisions and checks still open.
- GEMINI_REVIEW_PROMPT: the round-1 review prompt, unchanged.
Provenance tags: [RE] re-read at the pin with `git show 303a132:<path>` or `git grep -n <pat> 303a132`. [REV] a claim from the confirm-pass review (comment 7307342989), kept only after a check at the pin. [GEM] Gemini's claim (E review, comment 7302225974; earlier A/B review 7301009062). [NEW] proposed here. [PARENT] verified by the parent session, not re-run here. [INFERRED] reasoned from code, not run.
Change from the earlier draft: E is split into E and E-cache; in round 2 E is split again into E1 and E2 (the text below that says "E" refers to what is now E1 plus E2). Gemini's E review verdict was CHANGE FIRST (three BLOCKs E-01..E-03, two SHOULD-FIX, one NIT). Some claims and line numbers were spot-checked; see "Verified this pass".

## Decisions (confirmed by the user: E-03 split and small-item placement)
(a) E is split. E1 = "no learning-state writes from GETs, no shadow side effects", ships first; #1652 is closed by hand after A, B, C, E1 and F land. E2 = worker near-miss recording plus cache, timeout and cadence, depends on E1. E-cache = no price-cache, DB-init or cache-fallback writes from GETs, a separate issue that ships after E2.
(b) Near-miss hour shadows are KEPT. Port the two hour near-miss `shadow=True` recordings (server.py:2959-2974) into the worker hour job (`HourPickScheduler._tick`, internal/council/pick_scheduler.py:500-552) and lower the default `HOUR_PICK_REFRESH_MINUTES` from 180 to 90 (pick_scheduler.py:31; 90 clears a 60 minute horizon + 15 minute resolver interval + a 4 to 6 minute resolver cycle, so a persistent leader is not skipped as a pending duplicate; see E2 step 8). This is E2. Gemini E-02 BLOCK applies to this change.
(c) Smaller Gemini items are folded in. E-04 into E. E-05 part 1 (pick_scheduler.py:550) into E, part 2 (server.py:3454 `str(exc)`) into A's sanitize family. E-06 into D3.
(d) No `HOUR_PICK_REFRESH_MINUTES` override in fly.toml at 303a132: only `HOUR_PICK_CACHE_SECONDS = "60"` at fly.toml:80 [RE: `git show 303a132:fly.toml | grep -n HOUR_PICK` returned only line 80; `git grep HOUR_PICK_REFRESH_MINUTES 303a132` hits only pick_scheduler.py:31,459,588 and internal/liveness.py:112,116; PARENT verified the same]. Live Fly secrets and env are NOT verified.
Carried from the earlier draft (unchanged):
- A: remove POST /api/scenario-memory (on merit).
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
   - Write sink: price_fetcher.py:126 opens `cache_path + ".lock"` (a write), :152 `os.replace` of the cache file, :450-453 `_save_json` under the lock [RE]. That a cold-cache GET actually writes data/price_cache.json is [GEM, RAN per Gemini]; I did not run it. The third site, state_vector.py:2118-2126 (`pick_reasons`, default `allow_hydration=True`, passes it to `_compute_technical_indicators` at :2126), is now read: it is called from `select_hourly_pick` (hourly_pick.py:131) without the flag, after the `_PICK_CACHE` early return misses, so the E-cache fix must thread the flag there too (E-cache item 1).
3. GET / reaching the hour writes: VERIFIED UNREACHABLE by reading (static, no instrumented run). `_ordered_hour_picks` is called only from `_pick_sections` (dashboard_context.py:370), whose callers are `build_learning_dashboard_context` (:471, called at server.py:1612 inside `_build_index_context`) and `_shell_pump_and_picks(include_picks=True)` (server.py:1129, called at :1500 inside `_degraded_index_context`). `_build_index_context` and `_degraded_index_context` are referenced only inside `_resolve_index_context` (server.py:862-885), which has no non-test caller; the home-page render path is `index()` (server.py:1745) -> cached HTML or `_ultra_minimal_index_html`, with the warm thread using `_render_index_html` (:898) -> `_minimal_index_context` (:1552), which never calls `_pick_sections`. Gemini's claim that server.py:1131, 1500 and 1612 make GET / a caller is not supported. E-cache item 5 is closed on this basis. A separate GET route that does reach the hour selector was found: GET /api/cockpit/stream (E-cache item 7).
4. E-04 test: `git grep _record_pick_in_learning_loop 303a132` finds only server.py:2721 (def), :2943 (the one call), tests/test_hourly_publish_gate.py:7 (import) and :118 (call) [RE]. So deleting the function breaks only that test.
5. E-05: pick_scheduler.py:502-503 `run_once` calls `_tick(reschedule=False)`; :550-551 is `if still_scheduled: schedule_in_seconds(...)` and never reads `reschedule` [RE]. server.py:3454 `return {"picks": [], "error": str(exc)}` [RE]. `public_error` lives in internal/api_errors.py:11 and is not imported in server.py at the pin (no hit for it in server.py) [RE]. Importing it is part of the fix.
6. Worker vs GET difference [RE]: `_tick` calls `select_hourly_pick` then `_record_hour_pick(pick, subnets, ctx)` for #1 only (pick_scheduler.py:525-526); no `score_universe`, no near-miss. `_record_hour_pick` (:182-226) handles HOLD via `record_hold_decision` and long via `record_pick_prediction` + `pick_history.record_hour_pick`. The GET (server.py:2943, 2948-2974) records #1 then near-miss #2 and #3 with `shadow=True`. On `select_hourly_pick` failure the GET falls back to `_highest_emission_pick` and records a HOLD (server.py:2899-2900); the worker records nothing (pick_scheduler.py:539-542).

## Gemini revision round (each claim checked at 303a132)
- A, C1: unchanged.
- B: step 8 added (shadow rows must not stamp scenario memory). Verified; placement changed from `_load_prediction_buckets` to `_resolved_predictions` because the former also feeds the unresolvable classification.
- E: step 1a added (shadow rows skip scenario linking and judge positions); refresh default was set to 75 in round 1 and is superseded by 90 in round 2 (E2 step 8); step 3 no longer calls `score_universe`, but Gemini's "reuse the single list" is not available as stated because `select_hourly_pick` returns only the pick dict, so a small change in hourly_pick.py is part of the step; hour tick timeout added; the accuracy-lift window and mixed-population surfaces are written into the acceptance check.
- E-cache: flag threading extended to `pick_reasons` and the other hydrating sites; item 5 closed (unreachable); item 7 added (GET /api/cockpit/stream).
- C2: sharpened to a bounded loop with explicit retry and fail-fast classes. C: citation fixed to ci-smoke.yml:62. D: D3 now includes updating tests/test_slice14a_integration.py:94-105.
- Nothing was run in this round.

## Overlaps with open issues
- #1653 (write-auth brute force): does not name scenario-memory [RE]. Separate issue.
- #1654 (resolver POSTs swallow exceptions): link to B only.
- #1655 (strict bucket): item 3 names POST /api/scenario-memory. A closes that item for this route; rest stays separate.
- No open issue covers F5 refresh removal, the refresher, or the deploy-guard retry. Not re-checked this pass.

## Round 2 (confirm-pass review, comment 7307342989; each point checked at 303a132)
- Applied: E split into E1 and E2; shadow side effects gated (`_link_scenario_memory`, `record_prediction_created`, trail, soul-map mirror, conviction and signal emits); judge scores kept via a read-only helper, no shadow positions; shadow postmortems excluded (tracker.py:196-205); shared cache lock, key and pure helper; 90s fenced tick with loading inside the bound; scenario pre-load; dedupe key; cadence 90; resolver citation fixed (resolver.py:1160); B retirement step, `_classify_unresolvable` check and hijack tests; E-cache gains GET /api/indicators-convergence and GET /api/signals, the unreached sites are marked, and the cockpit stream TTL and registry-write defects are added; site-fixes added.
- Not applied: the review's premise that web and worker are separate processes (fly.toml:36-38 says one process); its 85 minute option and its phase-alignment percentages (90 is used; the percentages were not reproduced); its "hold E-cache item 5 open" request does not apply (item 5 stays closed); items 3 and 4 stay undecided.
- Nothing was run in this round.
