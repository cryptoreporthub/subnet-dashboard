## OPEN_ITEMS
Held (nothing filed):
- This draft set and the Gemini prompt (GEMINI_REVIEW_PROMPT.md). Waiting on the user's go to file the issues. The prompt is posted on draft PR #1662 (comment 7303410921); Gemini's reply should be posted there too.
- Round 2 (confirm-pass review, comment 7307342989) is applied in this branch: E is split into E1 and E2, B and E-cache revised, site-fixes added. Not filed.
- Filing order: site-fixes, A, B, C1, C2, C, D, E1, E2, E-cache, F, G. E-cache ships after E2 (needs its lock, key and pure helper). #1652 closes by hand after A, B, C, E1 and F land. E1, E2, E-cache, B, site-fixes, F and G say "Refs #1652"; A, C, C1, C2, D and GEMINI_REVIEW_PROMPT carry no closing wording and were not edited in round 3. Real Model lines and issue numbers are added at filing; drafts keep placeholders.

Needs decisions or checks:
- E-cache item 5 (GET /): closed as unreachable by a code reading at 303a132 (README Verified item 3). An instrumented run was not done. Gemini disagreed on the merits; the code does not support its claim.
- SETTLED (round 3), E-cache item 3 (data/subnets.db cold-boot fallback) and item 4 (data/desearch_spend.json billing telemetry): accepted and carved out of the acceptance matrix.
- SETTLED (round 3), GET /api/signals: refresh and stale-store refresh are removed from the GET and move to the worker; tracked in draft G, and the data/signals.json row is out of E-cache. Open inside G: whether GET /api/signals/summary?refresh=true gets the same treatment, and the worker job interval.
- SETTLED (round 3), B step 9: prune legacy shadow-linked scenario rows (Option P); the sentinel option is dropped because it leaks into 8 or more readers.
- E1 step 4: judge scores reuse the existing `run_judges` (no new helper); the `judge_last5` contract is option (b) (shadow rows keep feeding it). SETTLED (round 3): the resolver's `prediction_resolve` trace row keeps writing for shadows.
- Cadence decision, now 90 (was 75): `HOUR_PICK_REFRESH_MINUTES` default 90 in E2 step 8. Arithmetic: 60 minute horizon + 15 minute resolver interval (fly.toml:50) + a real resolver cycle of 4 to 6 minutes (about 250s measured, cap 360s, fly.toml:51-53) = 79 to 81 minutes; 90 clears it. The due-grading guard is `if now < resolve_at:` at internal/council/resolver.py:1160 (:698 is inside `_is_expired`). Liveness stale threshold is 2 x 90 = 180 minutes.
- Draft F deletes `summarize_picks` (panel_summaries.py:186) and updates three tests that still reference it.
- Later removal (not in any issue): dead homepage helpers `_resolve_index_context` (server.py:862), `_shell_pump_and_picks` (:1129), `_degraded_index_context` (:1455), `_build_index_context` (:1600); no non-test caller.
- E-cache item 1 design: settled to a flag defaulting True, passed False from web callers, threaded through `select_hourly_pick` into `score_subnet_for_hour` and `pick_reasons` (hourly_pick.py:131). Round 2 traced the other sites by reading: reached by a web GET are convergence.py:68 and pipeline.py:125, :130; not reached are state_vector.py:637, :1260, :1266, root_context.py:92 and dpick_horizon.py:218.
- E2 note (round 3): a non-timeout resolver failure backs off to 30 minutes (60+30+6 = 96 minutes), so one hour tick can be skipped; `has_pending_duplicate` handles it. The `run_once()` re-arm is intentional and unchanged (pinned by tests/test_pick_scheduler.py).
- Worker cost of the near-miss step at a 90 minute cadence (no `score_universe`, pure `_score_and_select_hourly` helper, 90s tick timeout, scenario-memory pre-load): not measured. Also not measured: hit rate of the new hour-pick cache key once subnet prices are in it.
- Shadow side effects (E1): readers of `judge_scores_at_creation` found and kept (routes.py:288-312, tribunal_hero.py:187-223, conviction_bands.py:66, :117). Effect of skipping `record_prediction_created` on shadow lineage is by reading only (see above).

Backlog (parked by the user, unchanged):
- Browser watchlist and alert writes: auth handling is an open question. Details are withheld from this public PR and raised with the owner. Not tested live.
- Hook-text PR offer (rule 4 "ready-to-paste" wording).
- Fly token fix (user's).
- Handoff file out of date.
- Unknown whether the edited-out `@Gemini` mention on #1652 notified anyone.

## Could not verify (read this before filing)
- Prod env: Fly secrets, live env values (auth token settings, DESEARCH_API_KEY, any HOUR_PICK_REFRESH_MINUTES or PICK_SCHEDULER_ENABLED override set outside fly.toml), and the live worker /jobs output. Only committed fly.toml at 303a132 was read.
- Nothing was run. No test, no app run, no write-instrumented request. Every "write" claim is by code reading here, or Gemini's local RAN result, which I did not reproduce. This includes the cold-cache price_cache.json write, message_intel.db DDL on read, and the 15-17 soul_map writes per GET.
- Not re-checked this pass: readiness_cache.py:313-326, internal/health/routes.py:100-105, tests/test_audit_remediation.py ranges, fly.yml, .restless/openapi.json, the D1/D2 details, internal/liveness.py staleness at the 90 minute cadence (read at :112-116, not run), and the full soul_map write list. A's internal/learning/routes.py lines were checked at 1668, 1674, 1684, 1688 and 1695 only. readiness_cache.py:290-345 and fly.yml:222-258 were read in the Gemini revision round (C2); the guard was not run. state_vector.py:2118-2126 (the third hydration call site) is now read.
- Not read: static JS and templates (watchlist note), score_cache.py cost, whether anything else (docs, bots, dashboards) depends on hour near-miss shadow counts.
- Python version: prod runs 3.12; Gemini ran 3.11.2.
