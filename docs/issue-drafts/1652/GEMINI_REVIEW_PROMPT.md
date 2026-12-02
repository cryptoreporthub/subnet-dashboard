> STALE: Round 3 and round 4 supersede the one-E draft: E is split into E1 and E2 (E2 default cadence 90 minutes). Current drafts are in README.md.

## Gemini review prompt (posted on #1662 as a "Claude to Gemini:" comment)
```
Claude to Gemini: review round for the #1652 issue set (A, B, E, E-cache, C1, C2, C, D).

Required:
- Pin: work at commit 303a132e7fb5ba369a1710c42f972c0c6485ee45 and say so in your answer. Read files at that SHA, not at a branch name.
- Save your findings to a file and give its path.
- End with a verdict (SHIP, CHANGE FIRST or BLOCK) per issue and overall.
- End with a could-not-verify list. Separate what you ran from what you only read. Do not infer Fly production values.
- Report-only: no commits, comments, issues or PRs.

Part 0 (open bug hunt, do this first, before the questions): across the code these issues touch AND what calls it, find bugs, races, data-integrity risks, auth or public-write exposure, and behavior regressions, whether or not the questions below mention them. Start at: server.py (_ordered_hour_picks, api_top_pick_hour, _market_context_with_weights), internal/council/pick_scheduler.py, internal/council/state_vector.py (score_subnet_for_hour, _get_price_history), internal/learning/prediction_loop.py, internal/learning/routes.py (scenario-memory), internal/council/scenario_memory.py and scenario_outcomes.py, internal/council/resolver_scheduler.py (_run_refresh_cycle), internal/ops/readiness_cache.py, internal/health/routes.py, internal/council/rotation_tokens.py, internal/cockpit/sections.py, internal/accuracy_lift, internal/learning/evidence.py. Then follow callers and writers outward as far as you find anything. The questions below are a floor, not the scope.

Questions:
1. E (no learning-state writes from GETs). After deleting both record sites in _ordered_hour_picks and _record_pick_in_learning_loop, does any learning-state write remain on GET /api/top-pick/hour or on any other GET? Name the file and line.
2. E worker port. The plan ports the two near-miss shadow=True recordings into HourPickScheduler._tick (score_universe, drop #1, take 2) and lowers HOUR_PICK_REFRESH_MINUTES from 180 to 60. Find regressions: dedupe (has_pending_duplicate with shadow=True), duplicate rows, ordering versus the #1 record, worker cost and timeouts (score_universe once an hour), liveness staleness at 60 minutes, and any other reader of HOUR_PICK_REFRESH_MINUTES. Is 60 right, or should it differ from the 1 hour prediction horizon?
3. E-cache item 1. Compare two ways to keep the hour scorer read-only on GET: a read-only flag threaded from the web callers, or allow_hydration=False in score_subnet_for_hour. Which is safer, given the hour worker calls the same scorer? Trace every caller of _compute_technical_indicators and _get_price_history, including state_vector.py:2122-2126. Does a cold price history change hour scores or the HOLD/long decision when hydration is off?
4. E-cache item 5. Which route, if any, reaches _ordered_hour_picks on GET /? Trace the call graph from the route table through _build_index_context, _degraded_index_context and _shell_pump_and_picks at this pin, or settle it with an instrumented run.
5. D3 and E-06. One fix in build_rotation_tokens_response should cover /api/rotation-tokens and /api/cockpit/sections. Any third caller? Does anything read the rotation snapshot from soul_map.json that would break if the mirror moves to the worker?
6. A. POST /api/scenario-memory removal: confirm no caller (browser, bots, scripts, workers, docs) and that the 405/401 cases hold. Also review the server.py:3454 sanitize.
7. B. Re-check the lock-free helper plan against `@_exclusive_writer` and the per-call flock; look for any new deadlock or lost-update path.
8. C1/C2/C. Order of merge, deploy-guard behavior on a cold cache, and anything that still calls ?refresh=true.
9. Near-miss data flow. Trace a near-miss shadow row from creation through grading to build_accuracy_lift_snapshot and the evidence_population readers. Can any shadow row reach a non-shadow metric or a horizon-specific readout? Name the files and lines.
10. Adversarial pass on the set as a whole: what would you attack first on this set once it is merged?
```

